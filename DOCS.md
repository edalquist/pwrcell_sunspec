# Generac PWRcell Home Assistant Add-on

Integrates your Generac PWRcell system (Inverter, Battery, PV Links, REbus Beacon) directly into Home Assistant via SunSpec Modbus TCP and MQTT, with an integrated **Web Explorer** accessible via Home Assistant Ingress.

---

## Features

- **Automatic MQTT Discovery**: Automatically registers your PWRcell Inverter, Battery, PV Links, and REbus Beacon in Home Assistant's native Device & Entity Registry.
- **Embedded Web Explorer (Ingress)**: View live power flow, compare Modbus registers with push telemetry, inspect raw SunSpec points, and trigger manual syncs directly from the Home Assistant sidebar.
- **Control System Modes**: Select and switch system operating modes (`SELF_SUPPLY`, `CLEAN_BACKUP`, `PRIORITY_BACKUP`, etc.) directly from Home Assistant dashboards or the Web Explorer with full enum validation.
- **Automatic SSH Tunneling**: Automatically opens and maintains an SSH tunnel to your Generac Beacon to access the internal Modbus TCP and telemetry streams.
- **Persistent Configuration**: User-accessible configuration files (`ha_config.yaml`, `custom_groupings.yaml`, `devices.yaml`, and optional `groupings.yaml` / `blocked_fields.yaml` overrides) are stored in Home Assistant's public add-on config directory (`/addon_configs/<slug>`, mounted as `/config` inside the container) for easy editing and independent backup, while private credentials and runtime caches (`options.json`, `pwrcell.yaml`, `.ha_published_topics.json`, `.monotonic_offsets.json`, `sunspec-models/`, `known_hosts`) remain in `/data`. Existing `/data` user configs from `<= 3.9.0` are automatically and non-destructively migrated on first startup.

---

## Installation

### Option 1: Via Home Assistant Add-on Store (Recommended)

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fedalquist%2Fpwrcell_sunspec)

1. Click the button above to add this repository directly to your Home Assistant instance, or manually navigate to **Settings** > **Add-ons** > **Add-on Store**.
2. Click the three dots (menu) in the top right corner and select **Repositories**.
3. Add your repository URL:
   ```text
   https://github.com/edalquist/pwrcell_sunspec
   ```
4. Refresh or reload the Add-on Store.
5. Search for **Generac PWRcell** and click **Install**.

### Option 2: Local Add-on (For Development)

1. Copy or clone this repository into `/addons/pwrcell` on your Home Assistant OS host (using the Samba or SSH & Web Terminal add-on).
2. Go to **Settings** > **Add-ons** > **Add-on Store** > **Check for updates**.
3. Under the **Local add-ons** section, click **Generac PWRcell** and click **Install**.

---

## Configuration

In the Add-on **Configuration** tab, customize the following settings:

| Option | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `beacon_host` | string | `192.168.0.73` | IP address or hostname of your Generac Beacon on the local network. |
| `beacon_port` | integer | `22` | SSH port on the Generac Beacon (default: `22`). |
| `beacon_user` | string | `root` | SSH user for connecting to the Beacon. |
| `ssh_key` | password | `""` | *(Recommended)* Paste your SSH private key (PEM/OpenSSH format) directly here. |
| `ssh_key_file` | string | `"/share/pwrcell_ssh_key"` | Alternative path to an SSH private key file stored in `/share` (or `/config` inside `/addon_configs/<slug>`). Note: `/config` now maps to `/addon_configs/<slug>` rather than Home Assistant Core's `/config`. |
| `mqtt_host` | string | `"core-mosquitto"` | Hostname of your Home Assistant MQTT broker (default `core-mosquitto` for the official Mosquitto add-on). |
| `mqtt_port` | integer | `1883` | MQTT port (default: `1883`). |
| `mqtt_username` | string | `""` | MQTT username (leave blank if anonymous or using local broker integration). |
| `mqtt_password` | password | `""` | MQTT password. |
| `poll_rate` | integer | `12` | Interval in seconds for fast telemetry Modbus polling. |
| `config_poll_interval`| integer | `45` | Interval in seconds to sync physical front-panel keypad changes. |
| `slow_poll_interval` | integer | `300` | Interval in seconds for diagnostic accumulators. |
| `enable_web_explorer` | boolean | `true` | Launch the Web Explorer UI via Home Assistant Ingress. |
| `log_level` | string | `"INFO"` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `mock_mode` | boolean | `false` | Set to `true` to run against the built-in simulator for testing without live hardware. |
| `blocked_fields` | list of strings | `[]` | Extra SunSpec register patterns to block from mutation on top of the built-in defaults in `config/blocked_fields.yaml` (e.g., `inverter.EIconfig.Conn`, `battery.*.SoCMax`, or `<SERIAL>:pv_link.pvlink_status.Ena`). |
| `unblocked_fields` | list of strings | `[]` | SunSpec register patterns to explicitly allow even if matched by the built-in defaults or a broader `blocked_fields` rule (e.g., `inverter.EIconfig.ZExp`). Takes precedence over `blocked_fields`. |

### Safety Restriction Overrides (`blocked_fields` / `unblocked_fields`)

By default, grid-protection, trip-limit, and hardware-safety registers in `config/blocked_fields.yaml` are locked read-only across the Web Explorer, REST API, and Home Assistant MQTT Discovery. To customize restrictions out-of-band:
- Add patterns to **`blocked_fields`** in the Add-on Configuration tab to block additional registers (positive overrides).
- Add patterns to **`unblocked_fields`** to explicitly allow specific registers (negative overrides, which take precedence over `blocked_fields`).
- Alternatively, place a custom `blocked_fields.yaml` in the add-on's public config directory (`/addon_configs/<slug>/blocked_fields.yaml`, mapped to `/config/blocked_fields.yaml`).
- Patterns are case-insensitive, support `*` wildcards (e.g., `battery.*.SoCMax`), and can optionally be scoped to a single hardware serial number (`000100030004:pv_link.pvlink_status.Ena`). Save and restart the add-on to apply changes and update Home Assistant discovery.

---

## Web Explorer (Ingress)

When `enable_web_explorer` is enabled, click **Open Web UI** or toggle **Show in sidebar** in the add-on info panel.

The Web Explorer allows you to:
- Monitor live power gauges (Solar, Grid, Load, Battery).
- View all SunSpec register points across every device with enum symbol lookups.
- Select/deselect which metrics publish to Home Assistant MQTT Discovery using the **Select Recommended** or entity checkboxes.
- Issue real-time control commands (system mode changes, battery charge limits) with field validation.
- Inspect the live correlation comparison table between MQTT protobuf pushes and SunSpec Modbus registers.

For an in-depth walkthrough of all features, solver optimizations, and safety controls, see the [Web Explorer Technical Guide](docs/management_ui.md).

---

## Home Assistant Entities

Once the add-on connects to the MQTT broker, the following entities are automatically created in Home Assistant under **Settings** > **Devices & Services** > **MQTT**:

- **PWRcell Inverter**:
  - `sensor.pwrcell_inverter_grid_power` (W)
  - `sensor.pwrcell_inverter_solar_power` (W)
  - `sensor.pwrcell_inverter_load_power` (W)
  - `sensor.pwrcell_inverter_system_mode`
- **PWRcell Battery**:
  - `sensor.pwrcell_battery_state_of_charge` (%)
  - `sensor.pwrcell_battery_state_of_health` (%)
  - `sensor.pwrcell_battery_battery_power` (W)
  - Derived Battery Health & Runtime sensors (automatically computed with zero HA templates): pack & per-module Cell Voltage Skew (`mV`), Module Voltage Spread (`V`), Module Temperature Spread (`temperature_delta`), Effective Energy Capacity (`kWh`), DC Round-Trip Efficiency (`%`), Equivalent Full Cycles, Target SoC (`%`), Estimated Time to Target (`h`), and Estimated Target Time (`timestamp`).
- **PWRcell Controls**:
  - `select.rebus_beacon_rebus_dir_system_operating_mode` (Interactive dropdown with `SELF_SUPPLY`, `CLEAN_BACKUP`, `PRIORITY_BACKUP`, etc.)
- **PWRcell PV Links**:
  - String power (W) and accumulated energy (kWh) per string.

---

## Battery Health & Opt-In BMS Calibration

Open the Web Explorer and click **🔋 Battery Health** in the top header to view live pack and per-module diagnostics (auto-sized for any module count, e.g. 3–6+ modules) and export a ready-to-paste **100% stock-card Home Assistant Lovelace YAML** view (no HACS cards required) for 24-hour and 90-day Recorder charts.

### Opt-In BMS Calibration
BMS calibration is **disabled by default** and can be opted into from the **Battery Health** page inside the Web Explorer. When enabled, the add-on:
- Publishes `sensor`, `binary_sensor`, `button`, `number`, and `select` calibration entities to Home Assistant via MQTT Discovery (and automatically removes them if you toggle the feature back off).
- Runs a restart-safe, checksum-verified 4-phase state machine (`DISCHARGING → RESTING → RECHARGING → TOP_BALANCING → COMPLETING → IDLE`) persisted atomically to `/data/battery_calibration.json` with rolling `.bak` backup, corrupt-file quarantine, and automated hardware safety recovery.
- Supports both `SELL` (grid export) and `SELF_SUPPLY` (zero-export safe) discharge modes, configurable current/temperature/threshold limits, automatic setpoint snapshot & restore, grid-outage (`ISLANDED`) emergency abort to `PRIORITY_BACKUP`, and optional external MQTT write-locking while active.

For optional push notifications on phase transitions and daily due reminders, import [`blueprints/automation/pwrcell_battery_health_notifications.yaml`](blueprints/automation/pwrcell_battery_health_notifications.yaml) into Home Assistant (**Settings** > **Automations & Scenes** > **Blueprints** > **Import Blueprint**).

---

## Offline / Internet-Blocked Beacons

If you block outbound internet access from your Generac REbus Beacon at your router/firewall, stock Beacon watchdogs (`mqtt_reboot`, `check_internet`, and queued AWS MQTT bridges in `mosquitto.conf`) cause daily ~25-hour reboots, ~10-minute Ethernet resets, `mosquitto.db` bloat, an unrotated `2 GiB` `/var/log/lcm_core/binary_log`, and `sd_poller.db` cloud-queue bloat (`web_packages`) that can trigger SQLite lockouts and deadlock `sd_pusher`. Use [`util/beacon_local_only.sh`](util/beacon_local_only.sh) (`--status`, `--dry-run`, `--apply --ntp-server <lan-ntp-ip>`, `--revert`, opt-out `--keep-poller-db`) to safely harden the Beacon, install the `local_mqtt_live` watchdog (`/opt/pika/bin/check_local_mqtt_live.sh`) to keep `local/energy_recordset_live` flowing, prune/compact unsent `web_packages` in `sd_poller.db`, install `/etc/logrotate.d/lcm_binary_log` (`copytruncate`, `size 10M`, `rotate 5`), and safely truncate oversized `binary_log` (`>= 100 MiB`) in place while keeping local Modbus TCP, local Mosquitto telemetry, and SSH intact.

To provision an offline Beacon SD-card `.img` file (installing your SSH public key, enabling `sshd`, and opening SSH in `iptables`/`ip6tables`, via Docker on macOS or natively on Linux), see [`util/beacon_provision_image.sh`](util/beacon_provision_image.sh) and [`util/Dockerfile.beacon-provision`](util/Dockerfile.beacon-provision).
