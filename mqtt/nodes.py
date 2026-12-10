#!/usr/bin/env python3
"""
Node Data Processor - Decode MQTT packet data and create nodes.json
"""

import json
import requests
import configparser
import time
from datetime import datetime, timezone
from pathlib import Path

from meshcoredecoder import MeshCoreDecoder
from meshcoredecoder.types.enums import PayloadType, DeviceRole

from helpers.json_store import JsonStoreError, empty_doc, file_lock, quarantine_corrupt, read_json, write_json

def utc_iso(ts) -> str:
    """Epoch seconds -> ISO 8601 UTC string with a 'Z' suffix (e.g. 2026-12-01T22:20:02Z)."""
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat().replace('+00:00', 'Z')


def parse_iso_ts(value) -> int | None:
    """ISO string -> epoch seconds. 'Z' / offsets are honoured; naive strings are local time."""
    if not value or not isinstance(value, str):
        return None
    try:
        return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp())
    except ValueError:
        return None


class NodeDataProcessor:
    def __init__(self, log_file=None, api_url=None, output_file=None):
        """Initialize the node data processor"""
        self.nodes = {}
        # Keys changed in memory since the last save. Only these are written over the
        # file on save; everything else comes from disk, so other writers' edits (e.g.
        # the stale purge deleting a node) aren't undone by our in-memory copy.
        self._dirty = set()
        if log_file is None:
            log_file = "mqtt_logs/data_log.jsonl"
        self.log_file = Path(log_file)
        self.api_url = api_url
        self.api_nodes = {}
        self.output_file = output_file if output_file else "nodes.json"
        self.processed_lines = 0

        # Statistics for tracking
        self.stats = {
            'total_entries': 0,
            'packet_topic_entries': 0,
            'advert_packet_type': 0,
            'with_raw_hex': 0,
            'successfully_decoded': 0,
            'invalid_or_wrong_type': 0,
            'no_decoded_payload': 0,
            'skipped_older_timestamp': 0,
            'decode_errors': 0,
            'signature_verification_failed': 0
        }

        # Load config if available
        self._load_config()

        # Load existing nodes (to preserve first_seen across runs)
        # Only load from the specific output file for this region
        self._load_existing_nodes()

    def _load_config(self):
        """Load configuration from config.ini"""
        self.config = None
        try:
            config = configparser.ConfigParser()
            config.read('config.ini')
            if not self.api_url and config.has_option('meshcore', 'mqtt_api'):
                self.api_url = config.get('meshcore', 'mqtt_api')
            self.config = config
        except Exception as e:
            print(f"Could not load config: {e}")

    def fetch_api_data(self):
        """Fetch node data from the API"""
        if not self.api_url:
            return

        try:
            print("Fetching node data from API...")
            response = requests.get(self.api_url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict) and 'data' in data:
                    for node in data['data']:
                        public_key = node.get('public_key', '')
                        if public_key:
                            self.api_nodes[public_key] = node
                print(f"Fetched {len(self.api_nodes)} nodes from API")
        except Exception as e:
            print(f"Could not fetch API data: {e}")

    def _update_from_api_data(self, api_nodes_list):
        """Update nodes directly from API data (used when MQTT is not available)"""
        try:
            for api_node in api_nodes_list:
                public_key = api_node.get('public_key', '')
                if not public_key:
                    continue

                # Convert API node format to our node format
                # API nodes may have different field names, so we need to map them
                node_data = {
                    'public_key': public_key,
                    'device_time': api_node.get('device_time'),
                    'name': api_node.get('name', ''),
                    'device_role': api_node.get('device_role', api_node.get('role', 1)),
                    'location': api_node.get('location', {'latitude': 0, 'longitude': 0}),
                    'hash_mode': api_node.get('hash_mode', 0)
                }

                # Handle timestamps (stored as UTC with a 'Z' suffix)
                last_seen = api_node.get('last_seen')
                if isinstance(last_seen, (int, float)):
                    ts = int(last_seen)
                else:
                    ts = parse_iso_ts(last_seen)
                if ts is None:
                    ts = int(time.time())
                node_data['timestamp'] = ts
                node_data['last_seen'] = utc_iso(ts)

                # Handle first_seen
                if 'first_seen' in api_node:
                    node_data['first_seen'] = api_node['first_seen']
                elif public_key in self.nodes and 'first_seen' in self.nodes[public_key]:
                    node_data['first_seen'] = self.nodes[public_key]['first_seen']
                else:
                    node_data['first_seen'] = node_data['last_seen']

                # Update or add node (keep newer timestamp if both exist)
                if public_key in self.nodes:
                    existing_ts = self.nodes[public_key].get('timestamp', 0)
                    new_ts = node_data.get('timestamp', 0)
                    if new_ts > existing_ts:
                        # Preserve first_seen from existing node if it's older
                        if 'first_seen' in self.nodes[public_key]:
                            existing_first = self.nodes[public_key]['first_seen']
                            try:
                                existing_first_ts = parse_iso_ts(existing_first)
                                new_first_ts = parse_iso_ts(node_data['first_seen'])
                                if existing_first_ts is not None and new_first_ts is not None and existing_first_ts < new_first_ts:
                                    node_data['first_seen'] = existing_first
                            except Exception:
                                pass
                        self.nodes[public_key] = node_data
                        self._dirty.add(public_key)
                else:
                    self.nodes[public_key] = node_data
                    self._dirty.add(public_key)
        except Exception as e:
            print(f"Error updating from API data: {e}")

    def process_log_file(self, only_new=False):
        """Read and process entries from the log file"""
        if not self.log_file.exists():
            print(f"Log file not found: {self.log_file}")
            return

        with open(self.log_file, 'r') as f:
            lines = f.readlines()

        current_file_size = len(lines)

        # If file has shrunk (weekly rotation), reset the counter
        # This happens when a new week's log file is smaller than the previous week's
        if only_new and current_file_size < self.processed_lines:
            print(f"Detected log file rotation (file size decreased from {self.processed_lines} to {current_file_size} lines). Resetting line counter.")
            self.processed_lines = 0

        # Only process new lines if only_new is True
        lines_to_process = lines[self.processed_lines:] if only_new else lines
        self.processed_lines = len(lines)

        for line in lines_to_process:
            try:
                entry = json.loads(line.strip())
                self.stats['total_entries'] += 1
                if entry.get('topic', '').endswith('/packets'):
                    self.stats['packet_topic_entries'] += 1
                    self.process_packet(entry)
            except json.JSONDecodeError:
                continue

    def process_packet(self, entry):
        """Process a single packet entry"""
        try:
            data = entry.get('data', {})

            # Only process advertisement packets (type 4)
            if data.get('packet_type') == '4':
                self.stats['advert_packet_type'] += 1
                raw_hex = data.get('raw', '')
                if raw_hex:
                    self.stats['with_raw_hex'] += 1
                    self.decode_and_store(raw_hex, entry.get('timestamp'))
        except Exception as e:
            print(f"Error processing packet: {e}")
            self.stats['decode_errors'] += 1

    def decode_and_store(self, hex_string, log_timestamp):
        """Decode a packet and store node information"""
        try:
            packet = MeshCoreDecoder.decode_with_verification(hex_string)

            # Only process valid advertisement packets
            if not packet.is_valid or packet.payload_type != PayloadType.Advert:
                self.stats['invalid_or_wrong_type'] += 1
                return

            decoded = packet.payload.get('decoded')
            if not decoded:
                self.stats['no_decoded_payload'] += 1
                return

            # Verify packet signature if available
            signature_valid = True  # Default to True if signature validation not available
            if hasattr(decoded, 'signature_valid'):
                signature_valid = decoded.signature_valid

            if not signature_valid:
                print("Warning: Packet signature verification failed, skipping node")
                self.stats['signature_verification_failed'] += 1
                return

            # Extract node information
            public_key = decoded.public_key
            app_data = decoded.app_data if hasattr(decoded, 'app_data') and decoded.app_data else {}

            hash_mode = getattr(decoded, 'hash_mode', None)
            if hash_mode is None and isinstance(app_data, dict):
                hash_mode = app_data.get('hash_mode')
            if hash_mode is not None and hasattr(hash_mode, 'value'):
                hash_mode = hash_mode.value

            # Validate public_key
            if not public_key:
                self.stats['decode_errors'] += 1
                print("Warning: Packet decoded but has no public_key, skipping")
                return

            # last_seen / timestamp = when *we* received the advert (our clock).
            # The repeater's own clock (decoded.timestamp) can be far off -- e.g. running
            # ahead due to crystal drift -- so it is kept separately as device_time
            # and never decides whether the node counts as recently heard.
            if isinstance(log_timestamp, (int, float)) and log_timestamp > 0:
                received_ts = int(log_timestamp)
            else:
                received_ts = parse_iso_ts(log_timestamp) or int(time.time())
            device_ts = decoded.timestamp if isinstance(decoded.timestamp, (int, float)) and decoded.timestamp > 0 else None
            device_time = utc_iso(device_ts) if device_ts is not None else None

            existing = self.nodes.get(public_key)
            if existing:
                # Same advert heard again (another path/observer): keep the first hearing
                if device_time is not None and existing.get('device_time') == device_time:
                    self.stats['skipped_older_timestamp'] += 1
                    return
                # Older than what we have (e.g. replaying a log file out of order). A
                # same-second sighting may still fill in a missing device_time, as in MeshMQTT.
                existing_ts = existing.get('timestamp', 0) or 0
                fills_device_time = (received_ts == existing_ts and device_time is not None
                                     and not existing.get('device_time'))
                if received_ts < existing_ts or (received_ts == existing_ts and not fills_device_time):
                    self.stats['skipped_older_timestamp'] += 1
                    return

            # Build node entry
            last_seen_iso = utc_iso(received_ts)

            # Determine first_seen value
            if public_key in self.nodes:
                existing = self.nodes[public_key]
                # Prefer existing first_seen; fallback to previous last_seen or timestamp
                first_seen_value = existing.get('first_seen') or existing.get('last_seen')
                if not first_seen_value and existing.get('timestamp'):
                    first_seen_value = utc_iso(existing['timestamp'])
                first_seen_iso = first_seen_value or last_seen_iso
            else:
                first_seen_iso = last_seen_iso

            # Same fields and order as MeshMQTT's meshnodes.py, so either can write nodes_*.json
            node_data = {
                'public_key': public_key,
                'first_seen': first_seen_iso,
                'last_seen': last_seen_iso,
                'device_time': device_time,
                'timestamp': received_ts,
                'device_role': self._get_device_role(app_data.get('device_role') if app_data else None),
                'name': app_data.get('name', '') if app_data else '',
                'location': app_data.get('location', {'latitude': 0, 'longitude': 0}) if app_data else {'latitude': 0, 'longitude': 0},
                'hash_mode': hash_mode
            }

            # Merge with API data if available
            if public_key in self.api_nodes:
                api_node = self.api_nodes[public_key]
                # Update location from API if available and not already set
                if node_data['location']['latitude'] == 0 and api_node.get('location'):
                    node_data['location'] = api_node['location']
                # Update name from API if packet doesn't have one
                if not node_data['name'] and api_node.get('name'):
                    node_data['name'] = api_node['name']

            self.nodes[public_key] = node_data
            self._dirty.add(public_key)
            self.stats['successfully_decoded'] += 1

        except Exception as e:
            print(f"Error decoding packet: {e}")
            self.stats['decode_errors'] += 1

    def _get_device_role(self, role):
        """Convert device role enum to numeric value"""
        # DeviceRole enum values:
        # 1: ChatNode (companion)
        # 2: Repeater
        # 3: RoomServer
        # 4: Sensor
        if isinstance(role, DeviceRole):
            return role.value
        elif isinstance(role, int):
            return role
        else:
            return 1

    def _load_existing_nodes(self):
        """Load nodes from an existing output file to preserve fields like first_seen"""
        try:
            existing_path = Path(self.output_file)
            if not existing_path.exists():
                return
            try:
                data = read_json(str(existing_path), default=None)
            except JsonStoreError as e:
                # Don't start empty and then overwrite the file with only new nodes:
                # keep the unreadable file for recovery.
                print(f"Could not parse existing nodes file: {e}")
                with file_lock(str(existing_path)):
                    quarantine_corrupt(str(existing_path))
                return
            now_ts = int(time.time())
            migrated = set()
            if isinstance(data, dict) and 'data' in data and isinstance(data['data'], list):
                for node in data['data']:
                    pk = node.get('public_key')
                    if not pk:
                        continue
                    if self._upgrade_node(node, now_ts):
                        migrated.add(pk)
                    # Ensure required fields exist
                    if 'timestamp' not in node and 'last_seen' in node:
                        ts = parse_iso_ts(node['last_seen'])
                        if ts is None:
                            continue
                        node['timestamp'] = ts
                    self.nodes[pk] = node
            if migrated:
                # Not marked dirty: save_nodes_json upgrades old-format entries it reads
                # from disk, and marking them would revive nodes other writers delete.
                print(f"Upgraded {len(migrated)} node(s) in {existing_path} to the new time fields")
        except Exception as e:
            print(f"Could not load existing nodes: {e}")

    @classmethod
    def _upgrade_node(cls, node, now_ts: int) -> bool:
        """Bring a stored node up to the current format. True if it changed."""
        if 'device_time' not in node:
            cls._migrate_legacy_node(node, now_ts)
            return True
        if 'device_timestamp' in node:
            # Older MeshBuddy builds also kept the clock as epoch seconds
            node.pop('device_timestamp')
            return True
        return False

    @staticmethod
    def _legacy_local_z_to_utc(value):
        """Old files wrote local time with a 'Z' suffix. Re-express it as real UTC."""
        if not isinstance(value, str) or not value.strip():
            return value
        try:
            naive = datetime.fromisoformat(value.strip().removesuffix('Z'))
            if naive.tzinfo is not None:
                return value
            return utc_iso(naive.timestamp())
        except (ValueError, OverflowError, OSError):
            return value

    @classmethod
    def _migrate_legacy_node(cls, node, now_ts: int) -> None:
        """Upgrade a node written before device_time existed (same rules as MeshMQTT):
        - last_seen/first_seen were local time labelled 'Z' -> convert to true UTC.
        - timestamp was max(received, node clock), so a fast clock could date it in the
          future and it would never update. Clamp future values to now; the next advert
          sets the real receive time. The node's clock is unknown, so device_time is None.
        """
        for key in ('last_seen', 'first_seen'):
            if key in node:
                node[key] = cls._legacy_local_z_to_utc(node[key])
        ts = node.get('timestamp')
        if isinstance(ts, (int, float)) and ts > now_ts:
            node['timestamp'] = now_ts
            node['last_seen'] = utc_iso(now_ts)
            first_ts = parse_iso_ts(node.get('first_seen'))
            if first_ts is None or first_ts > now_ts:
                node['first_seen'] = node['last_seen']
        # Put device_time right after last_seen, as MeshMQTT does
        rebuilt = {}
        for k, v in node.items():
            rebuilt[k] = v
            if k == 'last_seen':
                rebuilt['device_time'] = None
        rebuilt.setdefault('device_time', None)
        node.clear()
        node.update(rebuilt)

    @staticmethod
    def _merge_node(ours, theirs):
        """Pick between our updated copy of a node and the one on disk: newest receive
        time wins, keeping the earliest first_seen of the two."""
        if theirs is None:
            return ours
        if theirs.get('timestamp', 0) > ours.get('timestamp', 0):
            winner, other = theirs, ours
        else:
            winner, other = ours, theirs
        first_w, first_o = parse_iso_ts(winner.get('first_seen')), parse_iso_ts(other.get('first_seen'))
        if first_o is not None and (first_w is None or first_o < first_w):
            winner = {**winner, 'first_seen': other['first_seen']}
        return winner

    def save_nodes_json(self, output_file=None):
        """Merge our changed nodes into the JSON file and save it.

        Nodes we haven't touched since the last save are taken from the file, so
        deletions and edits made by other writers stick. Afterwards memory matches
        the file.
        """
        if output_file is None:
            output_file = self.output_file

        with file_lock(output_file):
            try:
                on_disk = read_json(output_file, default=None)
            except JsonStoreError as e:
                print(f"Could not parse {output_file} before saving: {e}")
                quarantine_corrupt(output_file)
                on_disk = None

            if isinstance(on_disk, dict) and isinstance(on_disk.get('data'), list):
                merged = {n['public_key']: n for n in on_disk['data']
                          if isinstance(n, dict) and n.get('public_key')}
                # Entries in the old format (from an older writer) are upgraded before
                # comparing, so a future-dated legacy timestamp can't win the merge
                now_ts = int(time.time())
                for n in merged.values():
                    self._upgrade_node(n, now_ts)
                for pk in self._dirty:
                    node = self.nodes.get(pk)
                    if node and node.get('public_key'):
                        merged[pk] = self._merge_node(node, merged.get(pk))
            else:
                # No usable file: what we have in memory is all there is
                merged = {pk: n for pk, n in self.nodes.items() if n.get('public_key')}

            data = {
                "timestamp": utc_iso(time.time()),
                "data": sorted(merged.values(), key=lambda x: x['public_key'])
            }
            write_json(output_file, data)

        self.nodes = merged
        self._dirty.clear()

        # print(f"\nSaved {len(sorted_nodes)} nodes to {output_file}")
        # self._print_stats()

    def create_empty_nodes_file(self, output_file=None):
        """Create an empty node file if it doesn't exist"""
        if output_file is None:
            output_file = self.output_file

        # Check if file exists (under the lock so we can't clobber a concurrent first write)
        with file_lock(output_file):
            if not Path(output_file).exists():
                write_json(output_file, empty_doc())
                print(f"Created empty node file: {output_file}")

    def _print_stats(self):
        """Print processing statistics"""
        print("\n=== Processing Statistics ===")
        print(f"Total log entries processed: {self.stats['total_entries']}")
        print(f"Entries with /packets topic: {self.stats['packet_topic_entries']}")
        print(f"Advert packets (type 4): {self.stats['advert_packet_type']}")
        print(f"With raw hex data: {self.stats['with_raw_hex']}")
        print(f"Successfully decoded: {self.stats['successfully_decoded']}")
        print(f"Invalid/wrong payload type: {self.stats['invalid_or_wrong_type']}")
        print(f"No decoded payload: {self.stats['no_decoded_payload']}")
        print(f"Skipped (older timestamp): {self.stats['skipped_older_timestamp']}")
        print(f"Decode errors: {self.stats['decode_errors']}")
        print(f"Signature verification failed: {self.stats['signature_verification_failed']}")
        print("=" * 30)

    def run(self, only_new=False):
        """Process log file and create nodes.json"""
        print(f"Processing {self.log_file}...")
        # Reset stats for this run
        if not only_new:
            self.stats = {
                'total_entries': 0,
                'packet_topic_entries': 0,
                'advert_packet_type': 0,
                'with_raw_hex': 0,
                'successfully_decoded': 0,
                'invalid_or_wrong_type': 0,
                'no_decoded_payload': 0,
                'skipped_older_timestamp': 0,
                'decode_errors': 0,
                'signature_verification_failed': 0
            }
        # Fetch API data first (only on initial run)
        if not only_new and not self.api_nodes:
            self.fetch_api_data()
        # Then process local packets
        self.process_log_file(only_new=only_new)
        self.save_nodes_json()


def get_region_log_names():
    """Get all unique log names from config.ini [region_logs] section"""
    try:
        config = configparser.ConfigParser()
        config.read('config.ini')
        if not config.has_section('region_logs'):
            return []

        # Get unique log names (values in the region_logs section)
        log_names = set()
        for region, log_name in config.items('region_logs'):
            log_names.add(log_name.lower())
        return sorted(list(log_names))
    except Exception as e:
        print(f"Could not read region_logs from config: {e}")
        return []


def get_region_log_file(log_name):
    """Get the log file path for a given log name"""
    log_dir = Path("mqtt_logs")
    if log_name == "data_log":
        return log_dir / "data_log.jsonl"
    else:
        return log_dir / f"data_log_{log_name}.jsonl"


def process_all_regions(api_url=None, watch=False, create_combined=True):
    """Process all region log files and create separate nodes files"""
    log_names = get_region_log_names()

    if not log_names:
        print("No region logs found in config.ini. Processing default data_log.jsonl")
        log_names = ["data_log"]

    print(f"Found {len(log_names)} region log(s): {', '.join(log_names)}")

    all_nodes = {}  # For combined nodes.json
    processors = {}  # Track processors for watch mode

    # Process each region
    for log_name in log_names:
        log_file = get_region_log_file(log_name)
        output_file = f"nodes_{log_name}.json" if log_name != "data_log" else "nodes.json"

        print(f"\n{'='*60}")
        print(f"Processing region: {log_name}")
        print(f"  Log file: {log_file}")
        print(f"  Output file: {output_file}")
        print(f"{'='*60}")

        processor = NodeDataProcessor(str(log_file), api_url=api_url, output_file=output_file)

        if watch:
            processors[log_name] = processor
        else:
            processor.run(only_new=False)
            # Collect nodes for combined file, keeping the newest timestamp for each node
            if create_combined:
                for public_key, node in processor.nodes.items():
                    if public_key not in all_nodes:
                        all_nodes[public_key] = node
                    else:
                        # Keep the node with the newer timestamp
                        existing_ts = all_nodes[public_key].get('timestamp', 0)
                        new_ts = node.get('timestamp', 0)
                        if new_ts > existing_ts:
                            all_nodes[public_key] = node

    # Create combined nodes.json if requested
    if create_combined and not watch and all_nodes:
        print(f"\n{'='*60}")
        print("Creating combined nodes.json...")
        print(f"{'='*60}")
        combined_processor = NodeDataProcessor()
        combined_processor.nodes = all_nodes
        combined_processor._dirty = set(all_nodes)
        combined_processor.output_file = "nodes.json"
        combined_processor.save_nodes_json()

    # Watch mode for multiple regions
    if watch:
        print("\nWatching for new packet data in all regions... (Ctrl+C to stop)")
        import time
        while True:
            try:
                for log_name, processor in processors.items():
                    log_file = processor.log_file
                    if log_file.exists() and log_file.stat().st_size > 0:
                        processor.run(only_new=True)
                time.sleep(5)  # Check every 5 seconds
            except KeyboardInterrupt:
                print("\nStopping watcher...")
                break


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Decode MQTT packet data and create nodes.json')
    parser.add_argument('--log', default=None, help='Input log file (if not specified, processes all region logs)')
    parser.add_argument('--output', default='nodes.json', help='Output JSON file (only used with --log)')
    parser.add_argument('--watch', action='store_true', help='Watch log file(s) for changes and update nodes.json continuously')
    parser.add_argument('--no-combined', action='store_true', help='Skip creating combined nodes.json when processing all regions')

    args = parser.parse_args()

    # If --log is specified, use single-file mode (backward compatibility)
    if args.log:
        processor = NodeDataProcessor(args.log)
        processor.output_file = args.output

        if args.watch:
            # Watch mode - continuously monitor the log file
            print("Watching for new packet data... (Ctrl+C to stop)")
            import time
            # Initial run
            processor.run(only_new=False)
            while True:
                try:
                    current_size = processor.log_file.stat().st_size if processor.log_file.exists() else 0
                    if current_size > 0:
                        # Process only new data
                        processor.run(only_new=True)
                    time.sleep(5)  # Check every 5 seconds
                except KeyboardInterrupt:
                    print("\nStopping watcher...")
                    break
        else:
            # One-time processing
            processor.run(only_new=False)
    else:
        # Multi-region mode: process all region logs
        config = configparser.ConfigParser()
        api_url = None
        try:
            config.read('config.ini')
            if config.has_option('meshcore', 'mqtt_api'):
                api_url = config.get('meshcore', 'mqtt_api')
        except Exception:
            pass

        process_all_regions(api_url=api_url, watch=args.watch, create_combined=not args.no_combined)


if __name__ == "__main__":
    main()