<div align="center">
  <img src="meshbuddy-emojis/meshbuddy.png" alt="MeshBuddy" width="200"/>
</div>

# MeshBuddy

A Discord bot for managing and monitoring MeshCore network repeaters and devices.

## What MeshBuddy Does

MeshBuddy is a comprehensive Discord bot that provides real-time monitoring and management capabilities for MeshCore mesh network nodes. The bot:

- **Monitors Repeaters**: Tracks active, offline, and duplicate repeater nodes in your mesh network
- **Manages Node Data**: Helps manage reserved nodes, removed nodes, and tracks node availability
- **Generates QR Codes**: Creates QR codes for easy contact addition to MeshCore devices
- **Provides Real-time Notifications**: Sends Discord alerts when new repeaters join the network with location links (if available)
- **Updates Channel Names**: Automatically updates Discord channel name with repeater counts (online, offline, dead, reserved)
- **Key Generation**: Generates MeshCore keypairs with custom hex prefixes via `/keygen`. Uses the Rust [meshcore-utils](https://github.com/samschlegel/meshcore-utils) keygen when available (faster); falls back to the Python [meshcore-keygen](https://github.com/agessaman/meshcore-keygen).
- **Data Source Selection**: Automatically uses MQTT or API polling based on configuration

### Discord Bot Commands

- **`/list [days]`** - Get a list of active repeaters (default: last 7 days)
- **`/offline [days]`** - Get a list of offline repeaters (default: last 14 days)
- **`/dupes [days]`** - Get a list of duplicate repeater prefixes
- **`/open [days]`** - Get a list of unused hex keys (01-FE)
- **`/prefix <hex> [days]`** - Check if a specific hex prefix is available
- **`/stats <hex> [days]`** - Get detailed stats for a specific repeater
- **`/qr <hex>`** - Generate a QR code for adding a contact
- **`/reserve <hex> <name>`** - Reserve a hex prefix for a repeater
- **`/release <hex>`** - Release a reserved hex prefix
- **`/remove <hex>`** - Remove a repeater from the active list
- **`/rlist`** - Get a list of reserved repeaters
- **`/xlist`** - Get a list of removed repeaters
- **`/keygen <prefix>`** - Generate a MeshCore keypair with a specific prefix
- **`/help`** - Show all available commands

## Installation

### Prerequisites

- Python 3.7 or higher
- Discord Bot Token (create one at https://discord.com/developers/applications)
- Access to a MeshCore MQTT broker API or use the provided `meshupdater.py` script

### Setup Steps

1. **Clone or download the repository:**
   ```bash
   git clone https://github.com/chrisdavis2110/MeshBuddy.git
   cd MeshBuddy
   ```

2. **Create a virtual environment:**
   ```bash
   python3 -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure the bot:**
   ```bash
   cp exampleconfig.ini config.ini
   ```

   Edit `config.ini` with your settings.

   **Data Source Configuration:**
   - Set `mqtt_enabled = True` in `[mqtt]` section to use MQTT (recommended for real-time updates)
   - Set `api_enabled = True` in `[api]` section to use API polling (fallback if MQTT is unavailable)
   - If both are enabled, MQTT takes priority
   - If neither is enabled, the bot will run but won't receive node updates

5. **Set up Discord Bot:**
   - Create a Discord application at https://discord.com/developers/applications
   - Create a bot and copy the token
   - Invite the bot to your server with appropriate permissions (Send Messages, Embed Links, Attach Files, Use Slash Commands, Manage Messages, Manage Channels, Manage Roles, View Channels)
   - Get the channel IDs for:
     - `repeater_status_channel_id`: Channel where repeater status counts will be displayed in the channel name
     - `bot_messenger_channel_id`: Channel where new node notifications will be sent

6. **Data Files:**
   The bot will automatically initialize required JSON files on startup if they don't exist:
   - `nodes.json` - Main data file containing all network nodes (created by MQTT subscriber or API polling)
   - `reservedNodes.json` - Tracks reserved hex prefixes for repeaters
   - `repeaterOwners.json` - Tracks repeater ownership information
   - `offReserved.json` - Tracks reserved nodes that have become active

7. **Optional: Rust keygen (recommended for `/keygen`)**
    The `/keygen` command is faster when the Rust **meshcore-utils** keygen is built. To use it you need **Cargo** (Rust’s build tool), which is installed as part of the Rust toolchain.

    **Install Rust and Cargo**

    - **macOS / Linux (rustup):**
      ```bash
      curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
      source "$HOME/.cargo/env"
      ```

    - **Ubuntu:** Install `curl` and build tools, then run the command above:
      ```bash
      sudo apt update
      sudo apt install -y curl build-essential
      curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
      source "$HOME/.cargo/env"
      ```

    **Build the keygen**

    From the MeshBuddy repo root:

    ```bash
    cd meshcore-utils
    cargo build --release
    ```

    The binary will be at `meshcore-utils/target/release/mc-keygen`. The bot looks for it there (or in your `PATH`). If the Rust keygen is not available, `/keygen` falls back to the Python meshcore-keygen module.


## Running the Bot

### Manual Execution

To run the Discord bot manually:

```bash
python hikari_bot.py
```

The bot will:
- Initialize required JSON files if they don't exist
- Start MQTT subscriber (if `mqtt_enabled = True`) or API polling (if `api_enabled = True`)
- Begin monitoring for new nodes and updating channel names
- Process all Discord commands

### Data Source

The bot automatically selects its data source based on configuration:

- **MQTT (Recommended)**: Real-time updates via MQTT broker subscription
  - Set `mqtt_enabled = True` in `[mqtt]` section
  - The bot subscribes to configured MQTT topics and processes packets in real-time
  - Creates/updates `nodes.json` automatically

- **API Polling**: Periodic updates via HTTP API
  - Set `api_enabled = True` in `[api]` section (and `mqtt_enabled = False`)
  - Polls the API at the configured interval (`api_poll_interval`)
  - Creates/updates `nodes.json` automatically

- **No Data Source**: Bot runs but won't receive node updates
  - Both `mqtt_enabled` and `api_enabled` are `False`
  - Bot can still process commands using existing `nodes.json` file

## Using Service Files

MeshBuddy can be run as a system service for automatic startup and continuous operation. Service files are provided for Linux (systemd).

### Linux (systemd)

The bot can run as a systemd service on Linux systems:

1. **Copy the service file:**
   ```bash
   sudo cp meshbuddy.service /etc/systemd/system/
   ```

2. **Edit the service file** to match your installation paths:
   ```bash
   sudo nano /etc/systemd/system/meshbuddy.service
   ```

   Update the following lines:
   - `WorkingDirectory` - Path to your MeshBuddy directory
   - `ExecStart` - Path to your Python executable and script
   - `User` - User to run the service as

3. **Enable and start the service:**
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable meshbuddy
   sudo systemctl start meshbuddy
   ```

4. **Check service status:**
   ```bash
   sudo systemctl status meshbuddy
   ```

5. **View logs:**
   ```bash
   journalctl -u meshbuddy -f
   ```

6. **Stop the service:**
   ```bash
   sudo systemctl stop meshbuddy
   ```

## Data Files

The bot uses several JSON files to manage node data. All files are automatically initialized on startup if they don't exist:

- **`nodes.json`** - Main data file containing all network nodes. Automatically created/updated by MQTT subscriber or API polling. Contains all nodes from all regions in a single file.
- **`reservedNodes.json`** - Tracks reserved hex prefixes for repeaters. Users can reserve prefixes before deploying repeaters.
- **`repeaterOwners.json`** - Tracks repeater ownership information. Links Discord users to their repeaters.
- **`offReserved.json`** - Tracks reserved nodes that have become active. When a reserved repeater goes online, it's moved here.
- **`removedNodes.json`** - Tracks repeaters that have been removed or are offline (optional, created when nodes are removed via `/remove` command)

All files use the same structure:
```json
{
  "timestamp": "2026-01-21T09:31:50.444444Z",
  "data": [...]
}
```

## Features

### Automatic Node Monitoring

The bot automatically:
- Monitors `nodes.json` for new nodes and sends Discord notifications
- Includes location links in new node alerts (if node has location data) pointing to the category `map_url` or the global meshmap URL
- Updates the repeater status channel name with counts (✅ online, ⚠️ offline, ❌ dead, ⏳ reserved)
- Processes all nodes from a single `nodes.json` file

### Node Watcher (Optional)

The `node_watcher.py` script can run as a separate service and automatically:

- Moves reserved nodes to `offReserved.json` when a repeater with the same hex prefix is detected
- Removes nodes from `removedNodes.json` if they've advertised recently
- Adds repeaters to `removedNodes.json` if they haven't been seen in over 14 days

This script can be run manually or as a systemd service on Linux. Add the `--watch` flag to follow changes to `nodes.json`

## Configuration Details

### Discord Section
- `token`: Your Discord bot token
- `bot_owner_id`: Your Discord user ID (for admin commands)
- `repeater_owner_role_id`: Role ID to assign to users who claim repeaters
- `admin_role_ids` (optional): Comma-separated role IDs whose members, like the bot owner, can remove or unclaim any repeater and release any reservation. Unclaimed repeaters can only be removed by admins.
- `role_channel_id`: Channel ID of the channel for creating bot messages in
- `feed_channel_id`: Channel ID of the mqtt live feed
- `purge_days`: Number of days before purging old messages in feed channel

### API Section
- `api_enabled`: Set to `True` to enable API polling mode
- `api_url`: API endpoint URL for fetching node data
- `api_poll_interval`: How often to poll the API (in seconds, default: 900)

### MQTT Section
- `mqtt_enabled`: Set to `True` to enable MQTT mode (takes priority over API)
- `mqtt_url`: MQTT broker URL
- `mqtt_port`: MQTT broker port
- `mqtt_username`: MQTT username
- `mqtt_password`: MQTT password
- `mqtt_transport`: Transport type (`websockets` or `tcp`)
- `mqtt_ws_path`: WebSocket path (if using websockets)
- `mqtt_tls`: Enable TLS (`True` or `False`)
- `mqtt_topics`: Comma-separated list of MQTT topics to subscribe to

### Region Logs Section
The IATA used from the MQTT topic will be used to map to a category log name. For example:

LAX = socal

will take and data from the LAX topic and place it into files label _socal.json, ie nodes_socal.json

### MeshMap Section
- `url`: Default base URL for the mesh map when a category does not set `map_url`. Location links in new node notifications append `?lat=...&long=...&zoom=10` to this base URL.

### Cetgory Section
Create separate categories in Discord and use the category ID as the section header
- `map_url`: Optional base URL for map links in **new repeater** Discord alerts for this category. If omitted or empty, `[meshmap] url` is used. Same query string as the global default (`?lat=...&long=...&zoom=10`).
- `center_lat`, `center_lon`, `radius_miles`: Optional. Limit this category to repeaters within `radius_miles` of this point (decimal degrees). Set all three; if any is missing or invalid, a warning is logged and no limit is applied. Repeaters that don't report a location are always included.
  - Applies to **new repeater** alerts, the counts in the `repeater_channel_id` channel name, and every command that reads repeaters (`/list`, `/offline`, `/dupes`, `/xlist`, `/phash`, `/open`, `/prefix`, `/reserve`, `/stats`, `/qr`, `/claim`, `/unclaim`, `/owner`, `/remove`).
  - `/open`, `/prefix` and `/reserve` ignore repeaters outside the area, so a prefix used only outside it counts as available.
  - Reservations have no location, so `/rlist`, `/release` and reserved prefixes always cover the whole category.
- `nodes_file`: The name of the nodes file for this section, ie nodes_socal.json
- `removed_nodes_file`: The name of the removed nodes file for this section, ie removedNodes_socal.json
- `reserved_nodes_file`: The name of the reserved nodes file for this section, ie reservedNodes_socal.json
- `owners_file`: The name of the repeater owners file for this section, ie repeaterOwners_socal.json
- `repeater_channel_id`: The channel ID for the **voice** channel for this section for repeater status info
- `messenger_channel_id`: The channel ID for the repeater control for this section
- `hash_size`: Size of the prefix space for this category, in **bytes**. Controls how many hex characters are used for prefixes:
  - `1` → 1 byte prefixes (2 hex chars)
  - `2` → 2 byte prefixes (4 hex chars)
  - `3` → 3 byte prefixes (6 hex chars)

For each category:
- All list outputs (`/list`, `/offline`, `/dupes`, `/xlist`, `/rlist`) show prefixes using the configured length.
- `/open` computes unused prefixes within the per-category keyspace (`256^hash_size` total prefixes) and reports counts accordingly.
- Prefixes whose **first byte** is `00` or `FF` (e.g. `00**`, `00****`, `FF**`, `FF****`) are always excluded from the available set, regardless of `hash_size`.

## Troubleshooting

- **Bot not responding**: Check that the Discord token is correct in `config.ini`
- **No node data**: Ensure MQTT or API is enabled in config. The bot will automatically create `nodes.json` when it receives data.
- **Files not initializing**: Check that the bot has write permissions in the MeshBuddy directory
- **Service won't start**: Check the log files in the `logs/` directory for error messages
- **Permission errors**: Ensure the service user has read/write access to the MeshBuddy directory and log files
- **MQTT connection fails**: Check MQTT credentials and network connectivity. The bot will fall back to API polling if configured.
- **`/keygen` says no key generator available**: Build the Rust keygen with `cargo build --release` in `meshcore-utils/`, or install the Python `meshcore_keygen` module

## License

See LICENSE file for details.
