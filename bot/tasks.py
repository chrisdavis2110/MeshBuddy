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
- periodic_purge_stale_regional_nodes: Optionally removes stale entries from regional nodes_*.json and removedNodes_*.json files ([stale_nodes_purge] in config.ini).
- send_long_message: Sends a message that may exceed Discord's character limit by splitting into multiple messages.
"""

import json
import os
import asyncio
from datetime import datetime, timedelta
import hikari
from bot.core import bot, config, logger, CHECK, WARN, CROSS, RESERVED, purge_semaphore
from bot.utils import normalize_node, get_removed_nodes_set, get_server_emoji, is_node_removed, get_prefix_length_for_category, get_off_reserved_nodes_file_for_category, is_in_category_area, filter_to_category_area
from bot.helpers import check_reserved_repeater_and_add_owner, assign_repeater_owner_role
from bot.command_history import command_history
from helpers import load_data_from_json
from node_watcher import run_all_checks_once
from helpers.stale_nodes import purge_stale_nodes_from_regional_files, stale_after_days_from_config


# ============================================================================
# Channel Update Tasks
# ============================================================================

async def update_repeater_channel_name():
    """Update Discord channel name with device counts for all categories"""
    try:
        # Get all sections from config
        all_sections = config.sections()

        # Filter to only category sections (numeric section names)
        category_sections = []
        for section in all_sections:
            try:
                # Try to convert to int to see if it's a category ID
                category_id = int(section)
                # Check if it has the required keys
                if config.has_option(section, "repeater_channel_id") and config.has_option(section, "nodes_file"):
                    category_sections.append((category_id, section))
            except (ValueError, TypeError):
                # Not a numeric section, skip it
                continue

        # Update each category's repeater channel
        for category_id, section in category_sections:
            try:
                # Get category-specific files and channel
                nodes_file = config.get(section, "nodes_file", fallback="nodes.json")
                removed_nodes_file = config.get(section, "removed_nodes_file", fallback="removedNodes.json")
                reserved_nodes_file = config.get(section, "reserved_nodes_file", fallback="reservedNodes.json")
                channel_id = config.get(section, "repeater_channel_id", fallback=None)

                if not channel_id:
                    logger.debug(f"No repeater_channel_id for category {category_id}, skipping")
                    continue

                # Load category-specific nodes data
                data = load_data_from_json(nodes_file)
                if data is None:
                    logger.warning(f"Could not load {nodes_file} for category {category_id} - skipping")
                    continue

                contacts = data.get("data", []) if isinstance(data, dict) else data
                if not isinstance(contacts, list):
                    logger.warning(f"Invalid data format in {nodes_file} for category {category_id} - skipping")
                    continue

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

                # Filter out removed nodes (using category-specific removed file)
                repeaters = [r for r in repeaters if not is_node_removed(r, removed_nodes_file)]
                # Same repeaters as /list: only those in the category's area, if it has one
                repeaters = filter_to_category_area(repeaters, category_id)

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

                # Count reserved repeaters (category-specific)
                reserved_count = 0
                if os.path.exists(reserved_nodes_file):
                    try:
                        with open(reserved_nodes_file, 'r') as f:
                            reserved_data = json.load(f)
                            reserved_count = len(reserved_data.get('data', []))
                    except Exception as e:
                        logger.debug(f"Error reading {reserved_nodes_file}: {e}")

                # Format channel name with counts
                channel_name = f"{CHECK} {online_count} {WARN} {offline_count} {CROSS} {dead_count} {RESERVED} {reserved_count}"

                # Update channel name
                await bot.rest.edit_channel(int(channel_id), name=channel_name)
                # logger.info(f"Updated channel {channel_id} (category {category_id}) name to: {channel_name}")

            except Exception as e:
                logger.error(f"Error updating channel for category {category_id}: {e}")
                continue

    except Exception as e:
        logger.error(f"Error updating channel names: {e}")


async def periodic_channel_update():
    """Periodically update channel name"""
    while True:
        try:
            await update_repeater_channel_name()
            # Update every 15 minutes (900 seconds)
            await asyncio.sleep(900)
        except Exception as e:
            logger.error(f"Error in periodic channel update: {e}")
            # Wait 60 seconds before retrying on error
            await asyncio.sleep(60)


# ============================================================================
# Node Watcher Tasks
# ============================================================================

# Public keys seen per category on the last successful read of its nodes file.
# A category whose file can't be read keeps its previous set, so a bad read
# doesn't make every node in it look new on the next pass.
_known_keys_by_category: dict[int, set[str]] = {}

# Guild each messenger channel belongs to (a channel never changes guild)
_guild_id_by_channel: dict[int, int] = {}


async def _get_channel_guild_id(channel_id: int) -> int:
    """Get the guild a channel belongs to, with caching. Raises if the channel can't be fetched."""
    if channel_id not in _guild_id_by_channel:
        channel = await bot.rest.fetch_channel(channel_id)
        _guild_id_by_channel[channel_id] = channel.guild_id
    return _guild_id_by_channel[channel_id]


async def check_for_new_nodes():
    """Check all category-specific nodes files for new nodes and send Discord notifications to appropriate channels"""
    try:
        # Get all category sections from config
        all_sections = config.sections()

        # Filter to only category sections (numeric section names)
        category_sections = []
        for section in all_sections:
            try:
                # Try to convert to int to see if it's a category ID
                category_id = int(section)
                # Check if it has nodes_file and messenger_channel_id
                if config.has_option(section, "nodes_file") and config.has_option(section, "messenger_channel_id"):
                    category_sections.append((category_id, section))
            except (ValueError, TypeError):
                # Not a numeric section, skip it
                continue

        # Nodes per category read successfully this pass:
        # category_id -> {public_key: (node_data, category_id, messenger_channel_id, reserved_nodes_file, owner_file)}
        current_by_category: dict[int, dict] = {}
        guild_by_category: dict[int, int] = {}

        # Check each category's nodes file
        for category_id, section in category_sections:
            try:
                nodes_file = config.get(section, "nodes_file", fallback="nodes.json")
                messenger_channel_id = config.get(section, "messenger_channel_id", fallback=None)
                reserved_nodes_file = config.get(section, "reserved_nodes_file", fallback="reservedNodes.json")
                owner_file = config.get(section, "owners_file", fallback="repeaterOwners.json")

                if not messenger_channel_id:
                    continue

                # If this fails the category is skipped and keeps its previous keys,
                # so its new nodes are still alerted once the lookup works again
                guild_by_category[category_id] = await _get_channel_guild_id(int(messenger_channel_id))

                if not os.path.exists(nodes_file):
                    logger.debug(f"{nodes_file} not found for category {category_id} - skipping")
                    continue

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
                                break

                        with open(nodes_file, 'r') as f:
                            content = f.read().strip()
                            if not content:
                                if attempt < max_retries - 1:
                                    logger.debug(f"{nodes_file} appears empty, retrying in {retry_delay}s...")
                                    await asyncio.sleep(retry_delay)
                                    continue
                                else:
                                    logger.warning(f"{nodes_file} is empty after {max_retries} attempts - skipping")
                                    break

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
                            break

                if nodes_data is None:
                    continue

                # Map each current node key to the node with its category info
                category_nodes = {}
                for node in nodes_data.get('data', []):
                    public_key = node.get('public_key')
                    if public_key:
                        category_nodes[public_key] = (node, category_id, messenger_channel_id, reserved_nodes_file, owner_file)
                current_by_category[category_id] = category_nodes

            except Exception as e:
                logger.error(f"Error processing category {category_id}: {e}")
                continue

        # A key already known in any category of the same guild isn't new. Guilds are
        # independent, so categories in different guilds can share a nodes file.
        # A category whose area excludes the node doesn't count: it never alerted it.
        def known_in_guild(key: str, node: dict, guild_id: int) -> bool:
            return any(
                key in _known_keys_by_category.get(other_id, ()) and is_in_category_area(node, other_id)
                for other_id, other_guild_id in guild_by_category.items()
                if other_guild_id == guild_id
            )

        new_nodes = []
        for category_id, category_nodes in current_by_category.items():
            if category_id not in _known_keys_by_category:
                # First successful read of this category: take its nodes as the baseline
                logger.info(f"Initialized node watcher with {len(category_nodes)} existing nodes for category {category_id}")
                continue
            own_known = _known_keys_by_category[category_id]
            guild_id = guild_by_category[category_id]
            new_nodes.extend(
                entry for key, entry in category_nodes.items()
                if key not in own_known and not known_in_guild(key, entry[0], guild_id)
            )

        # Record this pass before sending, so a failed send doesn't re-alert;
        # categories that failed to load keep their previous keys.
        for category_id, category_nodes in current_by_category.items():
            _known_keys_by_category[category_id] = set(category_nodes)

        if new_nodes:
            logger.info(f"Found {len(new_nodes)} new node(s)")

            # Send notification for each new node to its category's messenger channel
            alerted = set()
            for node, category_id, messenger_channel_id, reserved_nodes_file, owner_file in new_nodes:
                public_key = node.get('public_key')
                guild_id = guild_by_category[category_id]
                if (guild_id, public_key) in alerted:
                    continue  # same node new in two categories of one guild this pass: alert once
                in_area = is_in_category_area(node, category_id)
                if in_area:
                    alerted.add((guild_id, public_key))

                # Format node information
                node_name = node.get('name', 'Unknown')
                prefix_length = get_prefix_length_for_category(category_id)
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
                            # Per-category map URL overrides [meshmap] url for this notification
                            category_section = str(category_id)
                            meshmap_url = (
                                (config.get(category_section, "map_url", fallback=None) or "").strip()
                                or config.get("meshmap", "url", fallback=None)
                            )
                            if meshmap_url:
                                # Build URL with location query parameters
                                location_link = f"{meshmap_url}?lat={lat}&long={lon}&zoom=10"
                                message += f" [View on Map]({location_link})"

                    # Check if this repeater matches a reserved node and add to category-specific owner file
                    user_id = await check_reserved_repeater_and_add_owner(
                        node, prefix, reserved_nodes_file, owner_file,
                        off_reserved_file=get_off_reserved_nodes_file_for_category(category_id),
                    )

                    # If this was a reserved repeater that became active, mark reservation as released
                    if user_id:
                        # Mark reservation released event (reservation was fulfilled/removed)
                        command_history.mark_reservation_released(category_id)

                    # If this was a reserved repeater that became active, assign roles
                    if user_id:
                        try:
                            await assign_repeater_owner_role(user_id, guild_id, category_id)
                        except Exception as e:
                            logger.error(f"Error assigning roles for reserved repeater: {e}")

                    if not in_area:
                        logger.info(f"New node {prefix} - {node_name} is outside the area of category {category_id} - not alerting")
                        continue

                    try:
                        await bot.rest.create_message(int(messenger_channel_id), content=message)
                        logger.info(f"Sent notification for new node: {prefix} - {node_name} to category {category_id} channel")

                        # Mark new node added event for command history
                        command_history.mark_new_node_added(category_id)
                    except Exception as e:
                        logger.error(f"Error sending new node notification to category {category_id}: {e}")

                # elif node.get('device_role') == 1:
                #     message = f"## {emoji_new}  **NEW COMPANION ALERT**\nSay hi to **{node_name}** on West Coast Mesh {emoji_wcmesh} 927.875"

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


def _purge_stale_regional_nodes_thread(stale_after_days: int, use_glob: bool) -> None:
    """Run stale-node purge using process-wide config (safe for asyncio.to_thread)."""
    purge_stale_nodes_from_regional_files(
        config,
        stale_after_days=stale_after_days,
        quiet=True,
        use_glob=use_glob,
    )


async def periodic_purge_stale_regional_nodes():
    """
    Periodically drop entries from regional ``nodes_*.json`` whose ``last_seen`` / ``last_heard``
    is at least N days old. Enable with ``[stale_nodes_purge] enabled = true``.

    Threshold: ``stale_after_days`` or ``days`` in that section (default 30).
    """
    stale_after_days = stale_after_days_from_config(config, fallback=30)
    use_glob = True
    interval = 86400
    if config.has_section("stale_nodes_purge"):
        use_glob = config.getboolean("stale_nodes_purge", "use_glob", fallback=True)
        try:
            interval = max(3600, config.getint("stale_nodes_purge", "interval_seconds", fallback=86400))
        except (ValueError, TypeError):
            interval = 86400

    await asyncio.sleep(120)
    while True:
        try:
            await asyncio.to_thread(
                _purge_stale_regional_nodes_thread,
                stale_after_days,
                use_glob,
            )
        except Exception as e:
            logger.error(f"Error in periodic stale regional nodes purge: {e}")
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
# Message Purge Tasks
# ============================================================================

async def purge_old_messages_from_channel(channel_id: int, log_prefix: str = "") -> tuple[int, int]:
    """
    Purge messages older than configured days from a channel (default: 4 days from config).

    Args:
        channel_id: The ID of the channel to purge
        log_prefix: Optional prefix for log messages

    Returns:
        Tuple of (deleted_count, failed_count)
    """
    # Use semaphore to ensure only one purge operation at a time
    async with purge_semaphore:
        deleted_count = 0
        failed_count = 0

        try:
            target_channel = await bot.rest.fetch_channel(channel_id)

            # Check if channel is a text channel, news channel, or forum channel
            is_forum = isinstance(target_channel, hikari.GuildForumChannel)
            if not isinstance(target_channel, (hikari.GuildTextChannel, hikari.GuildNewsChannel, hikari.GuildForumChannel)):
                logger.debug(f"{log_prefix}Skipping channel {channel_id}: not a text, news, or forum channel")
                return (0, 0)

            # Get guild to check permissions
            if not target_channel.guild_id:
                logger.debug(f"{log_prefix}Skipping channel {channel_id}: not a guild channel")
                return (0, 0)

            # Check if bot has MANAGE_MESSAGES permission by attempting to fetch messages
            # If we can't access the channel, we'll know we don't have permission
            try:
                if is_forum:
                    # For forum channels, try to fetch threads to verify access
                    threads_response = await bot.rest.fetch_active_threads(target_channel.guild_id)
                    # Just verify we got a response (access granted)
                    _ = threads_response
                else:
                    # Try to fetch a single message to verify we have access
                    # This will fail with ForbiddenError if we don't have permission
                    async for _ in target_channel.fetch_history().limit(1):
                        break
            except hikari.ForbiddenError:
                logger.warning(f"{log_prefix}Skipping channel {channel_id}: bot lacks permission to access channel")
                return (0, 0)
            except Exception as e:
                logger.debug(f"{log_prefix}Could not verify permissions for channel {channel_id}: {e}")
                # Continue anyway, will fail gracefully when trying to delete
                pass

            # Get purge days from config (default: 4 days)
            try:
                purge_days = int(config.get("discord", "purge_days", fallback="4"))
            except (ValueError, TypeError):
                purge_days = 4

            # Calculate the cutoff time
            cutoff_time = datetime.now().astimezone() - timedelta(days=purge_days)
            cutoff_snowflake = hikari.Snowflake.from_datetime(cutoff_time)

            logger.info(f"{log_prefix}Starting purge of messages older than {purge_days} days from channel {channel_id}")

            # Handle forum channels differently - iterate through posts (threads)
            if is_forum:
                return await _purge_forum_channel(target_channel, cutoff_snowflake, log_prefix)

            # Regular text/news channel handling
            last_message_id = None

            # Fetch and delete messages in batches
            while True:
                try:
                    # Add a longer delay before fetching to avoid rate limits on fetch operations
                    await asyncio.sleep(1.0)

                    # Fetch messages (up to 100 at a time)
                    # Use fetch_history() which returns a LazyIterator
                    if last_message_id:
                        message_iterator = target_channel.fetch_history(before=last_message_id).limit(100)
                    else:
                        message_iterator = target_channel.fetch_history().limit(100)

                    # Convert iterator to list
                    messages = []
                    async for message in message_iterator:
                        messages.append(message)

                    if not messages:
                        break

                    # Filter messages older than 14 days
                    old_messages = [msg for msg in messages if msg.id < cutoff_snowflake]

                    if not old_messages:
                        # If no old messages in this batch, check if we should continue
                        if messages and messages[-1].id < cutoff_snowflake:
                            break
                        # Otherwise, continue to next batch
                        last_message_id = messages[-1].id
                        continue

                    # Delete messages individually (required for messages older than 14 days)
                    # Rate limit: 5 deletions per 5 seconds per channel
                    # Be very conservative: add delay between each deletion
                    batch_deleted = 0
                    for message in old_messages:
                        try:
                            await bot.rest.delete_message(channel_id, message.id)
                            deleted_count += 1
                            batch_deleted += 1

                            # Rate limiting: Discord allows 5 deletions per 5 seconds per channel
                            # Be very conservative - wait longer between deletions
                            if batch_deleted % 5 == 0:
                                # After every 5 deletions, wait 2 seconds to ensure we stay well under limit
                                await asyncio.sleep(2.0)
                            else:
                                # Longer delay between each deletion to spread them out more
                                await asyncio.sleep(0.5)

                        except hikari.NotFoundError:
                            # Message already deleted, skip
                            pass
                        except hikari.ForbiddenError:
                            # Don't have permission to delete this message, skip
                            failed_count += 1
                        except hikari.RateLimitError as e:
                            # Hit rate limit, wait for the retry_after time plus a buffer
                            wait_time = getattr(e, 'retry_after', 5.0)
                            # Add extra buffer to be safe
                            wait_time = max(wait_time + 1.0, 6.0)
                            logger.warning(f"{log_prefix}Rate limited, waiting {wait_time} seconds before continuing...")
                            await asyncio.sleep(wait_time)
                            # Don't retry immediately - skip this message and continue
                            # The rate limit bucket needs time to reset
                            failed_count += 1
                            # Reset batch counter to avoid compounding delays
                            batch_deleted = 0
                        except Exception as e:
                            logger.error(f"{log_prefix}Error deleting message {message.id} from channel {channel_id}: {e}")
                            failed_count += 1

                    # Update last_message_id for next batch
                    if messages:
                        last_message_id = messages[-1].id

                    # If we didn't find any old messages in this batch and the newest is recent, we're done
                    if not old_messages and messages and messages[-1].id >= cutoff_snowflake:
                        break

                    # Longer delay between batches to avoid rate limits (especially for fetching)
                    # This helps prevent hitting rate limits on the fetch_history endpoint
                    await asyncio.sleep(3.0)

                except hikari.NotFoundError:
                    logger.warning(f"{log_prefix}Channel {channel_id} not found or no access")
                    break
                except hikari.RateLimitError as e:
                    # Hit rate limit while fetching, wait and retry
                    wait_time = getattr(e, 'retry_after', 5.0)
                    # Add extra buffer to be safe
                    wait_time = max(wait_time + 1.0, 6.0)
                    logger.warning(f"{log_prefix}Rate limited while fetching, waiting {wait_time} seconds...")
                    await asyncio.sleep(wait_time)
                    # Continue the loop to retry
                    continue
                except Exception as e:
                    logger.error(f"{log_prefix}Error fetching messages from channel {channel_id}: {e}")
                    # Wait a bit before retrying to avoid hammering the API
                    await asyncio.sleep(2)
                    break

            if deleted_count > 0 or failed_count > 0:
                logger.info(f"{log_prefix}Purge complete for channel {channel_id}: deleted {deleted_count}, failed {failed_count}")

            return (deleted_count, failed_count)

        except Exception as e:
            logger.error(f"{log_prefix}Error purging channel {channel_id}: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return (0, 0)


async def _purge_forum_channel(forum_channel: hikari.GuildForumChannel, cutoff_snowflake: hikari.Snowflake, log_prefix: str = "") -> tuple[int, int]:
    """
    Purge messages older than specified days from a forum channel by iterating through all posts (threads).

    Args:
        forum_channel: The forum channel to purge
        cutoff_snowflake: The snowflake ID representing the cutoff time
        log_prefix: Optional prefix for log messages

    Returns:
        Tuple of (deleted_count, failed_count)
    """
    deleted_count = 0
    failed_count = 0

    try:
        logger.info(f"{log_prefix}Forum channel detected, fetching all threads (posts)...")

        # Fetch active threads for this specific forum channel
        active_threads = []
        try:
            # Fetch all active threads in the guild, then filter by parent channel
            threads_response = await bot.rest.fetch_active_threads(forum_channel.guild_id)

            # Debug: inspect the response structure
            logger.debug(f"{log_prefix}Threads response type: {type(threads_response)}")
            logger.debug(f"{log_prefix}Threads response dir: {[attr for attr in dir(threads_response) if not attr.startswith('_')]}")

            # Try different ways to access threads
            threads_to_check = []

            # Method 1: Check for 'threads' attribute
            if hasattr(threads_response, 'threads'):
                threads_dict = threads_response.threads
                if isinstance(threads_dict, dict):
                    threads_to_check = list(threads_dict.values())
                elif hasattr(threads_dict, '__iter__'):
                    threads_to_check = list(threads_dict)

            # Method 2: Check if response itself is iterable or a dict
            if not threads_to_check:
                if isinstance(threads_response, dict):
                    # Check common keys
                    for key in ['threads', 'data', 'items', 'results']:
                        if key in threads_response:
                            value = threads_response[key]
                            if isinstance(value, dict):
                                threads_to_check = list(value.values())
                            elif hasattr(value, '__iter__'):
                                threads_to_check = list(value)
                            break
                elif hasattr(threads_response, '__iter__') and not isinstance(threads_response, (str, bytes)):
                    # Try iterating directly
                    try:
                        threads_to_check = list(threads_response)
                    except:
                        pass

            # Method 3: Check all attributes that might contain threads
            if not threads_to_check:
                for attr_name in ['threads', 'data', 'items', 'results', 'channels']:
                    if hasattr(threads_response, attr_name):
                        attr_value = getattr(threads_response, attr_name)
                        if isinstance(attr_value, dict):
                            threads_to_check = list(attr_value.values())
                            break
                        elif hasattr(attr_value, '__iter__') and not isinstance(attr_value, (str, bytes)):
                            threads_to_check = list(attr_value)
                            break

            logger.debug(f"{log_prefix}Found {len(threads_to_check)} threads to check")

            # Filter threads that belong to this forum channel
            for thread in threads_to_check:
                try:
                    parent_id = getattr(thread, 'parent_id', None) or getattr(thread, 'parent_channel_id', None)
                    if parent_id == forum_channel.id:
                        active_threads.append(thread)
                        logger.debug(f"{log_prefix}Found active thread: {thread.id}")
                except Exception as e:
                    logger.debug(f"{log_prefix}Error checking thread: {e}")
                    continue
        except Exception as e:
            logger.error(f"{log_prefix}Error fetching active threads: {e}")
            import traceback
            logger.error(traceback.format_exc())

        # Also fetch archived threads directly from the forum channel
        archived_threads = []
        try:
            # fetch_archived_public_threads returns an async iterator
            async for thread in forum_channel.fetch_archived_public_threads():
                archived_threads.append(thread)
                logger.debug(f"{log_prefix}Found public archived thread: {thread.id}")
        except Exception as e:
            logger.debug(f"{log_prefix}Could not fetch public archived threads: {e}")

        # Try fetching private archived threads too
        try:
            async for thread in forum_channel.fetch_archived_private_threads():
                archived_threads.append(thread)
                logger.debug(f"{log_prefix}Found private archived thread: {thread.id}")
        except Exception as e:
            logger.debug(f"{log_prefix}Could not fetch private archived threads: {e}")

        # Also try using REST API method with channel ID
        try:
            async for thread in bot.rest.fetch_public_archived_threads(channel=forum_channel.id):
                # Avoid duplicates
                if thread.id not in [t.id for t in archived_threads]:
                    archived_threads.append(thread)
                    logger.debug(f"{log_prefix}Found archived thread via REST API: {thread.id}")
        except Exception as e:
            logger.debug(f"{log_prefix}Could not fetch archived threads via REST API: {e}")

        all_threads = active_threads + archived_threads
        logger.info(f"{log_prefix}Found {len(all_threads)} thread(s) in forum channel")

        # Process each thread
        for thread in all_threads:
            try:
                # Add delay between threads to avoid rate limits
                await asyncio.sleep(1.0)

                thread_deleted = 0
                thread_failed = 0
                last_message_id = None

                # Fetch and delete messages from this thread
                while True:
                    try:
                        await asyncio.sleep(0.5)  # Delay before fetching

                        # Fetch messages from thread (threads are channels in Hikari)
                        # Need to fetch the thread as a channel first
                        thread_channel = await bot.rest.fetch_channel(thread.id)
                        if last_message_id:
                            message_iterator = thread_channel.fetch_history(before=last_message_id).limit(100)
                        else:
                            message_iterator = thread_channel.fetch_history().limit(100)

                        messages = []
                        async for message in message_iterator:
                            messages.append(message)

                        if not messages:
                            break

                        # Filter messages older than 14 days
                        old_messages = [msg for msg in messages if msg.id < cutoff_snowflake]

                        if not old_messages:
                            if messages and messages[-1].id < cutoff_snowflake:
                                break
                            last_message_id = messages[-1].id
                            continue

                        # Delete old messages
                        batch_deleted = 0
                        for message in old_messages:
                            try:
                                await bot.rest.delete_message(thread.id, message.id)
                                thread_deleted += 1
                                batch_deleted += 1

                                # Rate limiting
                                if batch_deleted % 5 == 0:
                                    await asyncio.sleep(2.0)
                                else:
                                    await asyncio.sleep(0.5)

                            except hikari.NotFoundError:
                                pass
                            except hikari.ForbiddenError:
                                thread_failed += 1
                            except hikari.RateLimitError as e:
                                wait_time = max(getattr(e, 'retry_after', 5.0) + 1.0, 6.0)
                                logger.warning(f"{log_prefix}Rate limited in thread {thread.id}, waiting {wait_time} seconds...")
                                await asyncio.sleep(wait_time)
                                thread_failed += 1
                                batch_deleted = 0
                            except Exception as e:
                                logger.error(f"{log_prefix}Error deleting message {message.id} from thread {thread.id}: {e}")
                                thread_failed += 1

                        if messages:
                            last_message_id = messages[-1].id

                        if not old_messages and messages and messages[-1].id >= cutoff_snowflake:
                            break

                        await asyncio.sleep(2.0)  # Delay between batches

                    except hikari.NotFoundError:
                        # Thread not found or no access
                        break
                    except hikari.RateLimitError as e:
                        wait_time = max(getattr(e, 'retry_after', 5.0) + 1.0, 6.0)
                        logger.warning(f"{log_prefix}Rate limited while fetching thread {thread.id}, waiting {wait_time} seconds...")
                        await asyncio.sleep(wait_time)
                        continue
                    except Exception as e:
                        logger.error(f"{log_prefix}Error fetching messages from thread {thread.id}: {e}")
                        break

                deleted_count += thread_deleted
                failed_count += thread_failed

                if thread_deleted > 0:
                    logger.info(f"{log_prefix}Deleted {thread_deleted} message(s) from thread {thread.id}")

            except Exception as e:
                logger.error(f"{log_prefix}Error processing thread {thread.id}: {e}")
                continue

        return (deleted_count, failed_count)

    except Exception as e:
        logger.error(f"{log_prefix}Error purging forum channel: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return (0, 0)


async def periodic_message_purge():
    """Periodically purge messages older than configured days from all configured messenger channels"""
    # Wait for bot to fully start
    await asyncio.sleep(30)

    while True:
        try:
            # Get all feed channel IDs from config
            channel_ids = set()

            # Add global feed channel if configured
            global_feed_id = config.get("discord", "feed_channel_id", fallback=None)
            if global_feed_id:
                try:
                    channel_ids.add(int(global_feed_id))
                except (ValueError, TypeError):
                    pass

            # Add category-specific feed channels
            for section in config.sections():
                try:
                    # Try to convert to int to see if it's a category ID
                    category_id = int(section)
                    # Check if it has feed_channel_id
                    feed_id = config.get(section, "feed_channel_id", fallback=None)
                    if feed_id:
                        try:
                            channel_ids.add(int(feed_id))
                        except (ValueError, TypeError):
                            pass
                except (ValueError, TypeError):
                    # Not a numeric section, skip
                    continue

            if not channel_ids:
                logger.debug("No feed channels configured for automatic purge")
            else:
                logger.info(f"Starting automatic purge of {len(channel_ids)} feed channel(s)")
                total_deleted = 0
                total_failed = 0

                for channel_id in channel_ids:
                    deleted, failed = await purge_old_messages_from_channel(
                        channel_id,
                        log_prefix=f"[Auto-purge] "
                    )
                    total_deleted += deleted
                    total_failed += failed
                    # Much longer delay between channels to avoid rate limits
                    # This is critical when purging multiple channels to avoid hitting global rate limits
                    await asyncio.sleep(10)

                if total_deleted > 0 or total_failed > 0:
                    logger.info(f"Automatic purge complete: {total_deleted} deleted, {total_failed} failed across {len(channel_ids)} channel(s)")

            # Run once per day (86400 seconds)
            await asyncio.sleep(86400)

        except Exception as e:
            logger.error(f"Error in periodic message purge: {e}")
            import traceback
            logger.error(traceback.format_exc())
            # Wait 1 hour before retrying on error
            await asyncio.sleep(3600)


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
