# PWRcell Management UI (Web Explorer) — Technical Guide

The **PWRcell Web Explorer** is the real-time diagnostic and configuration interface for Generac PWRcell systems. It normalizes proprietary Generac REbus MQTT push telemetry and SunSpec Modbus TCP register polling into a unified management grid.

Access the interface in your browser at `http://<host>:5555` or via the **Home Assistant sidebar** (Ingress). Telemetry streams reactively via Server-Sent Events (SSE) without page reloads.

---

## 1. UI Layout Overview

![PWRcell Web Explorer Overview Dashboard](images/ui_overview_unified.png)

The interface is structured into five functional areas:
1. **Top Header**: Live site power summary, operational mode controls, and global diagnostics.
2. **Left Sidebar**: Tree of discovered hardware devices and network re-scanning.
3. **Device Banner & Polling Plan**: Device metadata, view mode switcher, and polling set-cover optimization.
4. **Toolbar & Field Grid**: Search, model filters, and the telemetry register table.
5. **Footer Drawer**: Home Assistant MQTT discovery staging, preview, and topic cleanup.

---

## 2. Top Header & System Dashboard

### Real-Time Power Chips
Computed dynamically from active compound telemetry views:
- **Solar**: Instantaneous DC/AC generation from all PV strings ($W$).
- **Load**: Total household electrical power consumption ($W$), calculated as $P_{\text{load}} = P_{\text{solar}} + P_{\text{grid}} + P_{\text{battery}}$.
- **Grid**: Net utility grid exchange ($W$). Negative = export to grid; positive = import from grid.
- **Battery**: State of charge percentage ($0\text{--}100\%$) and active charge/discharge rate ($W$). Negative = discharging; positive = charging.

### System Operating Mode Selector
Writing to this dropdown issues an immediate Modbus command to `rebus_beacon.REbus_dir.SysMd` with enum verification:

| Mode | System Behavior |
| :--- | :--- |
| `SELF_SUPPLY` | Charges battery from surplus solar; discharges to cover home loads before exporting. |
| `CLEAN_BACKUP` | Holds battery at $100\%$ SoC for grid outages. Everyday loads do not cycle the battery. |
| `PRIORITY_BACKUP` | Charges battery to $100\%$ immediately from both solar and grid power. |
| `GRID_CONNECT` | Standard grid-tied PV operation; battery remains in standby. |
| `SAFETY_SHUTDOWN` | Opens AC contactor and initiates safe shutdown of DC bus and battery contactors. |
| `ARBITRAGE` | Scheduled time-of-use (TOU) battery cycling against utility tariff windows. |
| `FULL_EXPORT` | Discharges battery and exports maximum solar to the utility for demand programs. |

### Header Action Buttons
- **🔋 Battery Health**: Opens the detailed Battery Health diagnostics view, opt-in BMS calibration controls, and stock-card Lovelace YAML generator.
- **⚡ Compare Telemetry**: Opens the Modbus vs. MQTT push correlation analysis modal.
- **💡 Suggestions**: Surfaces candidate register pairings detected by the correlation engine.
- **🔒 Safety Policy**: Displays Modbus registers locked by system safety rules to prevent hazardous writes.
- **🔄 Sync Config**: Triggers an on-demand Modbus read of keypad setpoints without waiting for the background polling cycle.
- **Live Indicator**: Green pulsing dot indicates active SSE connection (`/api/stream`). Auto-reconnects if interrupted.
- **Mode Tag**: Indicates whether connected to live hardware via SSH tunnel or running the mock simulator (`--mock`).

---

## 3. Device Tree & Discovery (Left Sidebar)

### Device List
Select a device from the sidebar to inspect its registers:
- **REbus Beacon (Slave 1)**: System gateway and communications bridge.
- **PWRcell Inverter (Slave 8)**: Single/split-phase bi-directional inverter.
- **PWRcell Battery (Slave 9)**: Lithium-ion storage cabinet.
- **PV Links (Slaves 10+)**: DC-DC solar optimizers and string disconnects.
- **ICM**: Automatic transfer switch and load management module.

### Re-scan Modbus Network
Click **🔄 Re-scan** in the sidebar header to discover connected hardware:

![Device Discovery Re-scan Modal](images/ui_rescan_discovery.png)

- **Start / End Slave ID**: Modbus address probe range (default: `1` to `100`, max `247`).
- **Force full re-scan**: Deletes `devices.yaml` (`/config/devices.yaml` in the HA Add-on, or `config/devices.yaml` standalone) and clears cached SunSpec models on disk before scanning. Use when adding/replacing hardware or clearing stale devices.

---

## 4. Device Banner & Polling Optimization

### Device Metadata & Batch Controls
- **Metadata**: Hardware serial number, Modbus slave ID, firmware revision, supported SunSpec models, and field counts.
- **🔄 Poll All**: Synchronously polls every SunSpec model supported by this device.
- **Select Recommended**: One-click selection of standard energy monitoring entities for Home Assistant.
- **Deselect All**: Clears all entity export selections for this device.
- **📋 Apply to All**: Copies the current device's entity export selections to all peer devices of the same type (e.g. across multiple PV Links).

### View Modes
- **Unified Semantic View (✨ Default)**: Merges redundant multi-protocol inputs (e.g. Model 701 `CTPow`, Model 64208, and MQTT push) into single canonical concept rows (e.g., `inverter.concept.grid_power`). Automatically selects the optimal source.
- **All Registers View (📋 Raw)**: Shows every raw SunSpec register point, scale factor exponent (`*_SF`), and raw MQTT push field individually for low-level protocol debugging.

![All Registers Raw View](images/ui_all_registers_raw.png)

### Minimal Model Polling Plan
The built-in **Weighted Set-Cover Solver** minimizes Modbus bus traffic by polling only the SunSpec models necessary to cover all selected fields:
- **Polled Models**: Models actively queried during fast polling (e.g., `M701`, `M702`).
- **Models Avoided**: Models bypassed entirely (e.g., `M102`, `M160`, `M64208`), conserving bus bandwidth.
- **📋 Fields by Source ▾**: Expands a detailed breakdown of which fields are fulfilled by each model or protocol.
- **Source Pinning**: Click any source badge in the data table to force a field to a specific source. The solver recalculates around your pin.
- **↺ Reset to Auto**: Reverts manual pins to the mathematical optimum.

---

## 5. Toolbar: Search, Filters & Display Options

- **Search Box**: Multi-term fuzzy filtering by field name, register key (`CTPow`), display label, unit, or description.
- **Model Dropdown**: Restricts the grid to a specific SunSpec model (e.g. `Model 701: DER AC Measurement`).
- **Group by Model**: Sections table rows under collapsible model headers.
- **Hide Scale Factors**: Suppresses raw `*_SF` exponent registers since displayed values are already scaled.
- **Hide Combined Raw**: In Unified view, hides raw inputs covered by an active merged concept.
- **Multi-Sort Mode**: Enables multi-column table sorting without holding `Shift`.
- **Filter Pills**: Instant one-click filters:
  - `All Fields`, `⚡ Merged View`, `Selected for HA`, `Sensors`, `Controls & Selects`
  - `🔒 Protected`, `⚡ Primary`, `🏷️ Diagnostic`, `MQTT Push`, `Modbus`, `Scale Factors`

---

## 6. Field Data Table & Row Actions

### Columns
- **HA**: Export checkbox for Home Assistant MQTT discovery.
- **Sources**: Badges showing candidate sources. Green outline = active optimal source; solid fill = pinned source.
- **Field Name & Label**: Canonical label and monospace internal register key.
- **Current Value**: Live updating value. Flashes green (increase), amber (decrease), or blue (state/enum change).
- **Unit**: Engineering unit ($W$, $V$, $A$, $Hz$, $\%$, $^{\circ}C$, $kWh$).
- **Source**: Current data source (`MQTT` or `Modbus M<id>`).
- **Type / Platform**: Entity category dropdown (`Primary`, `Diagnostic`, `System`, `Disabled`) and HA platform (`sensor`, `number`, `select`).
- **Actions**: Contextual action buttons.

---

### Row Action Modals

#### 1. Modbus Register Details Inspector (🔍)
Displays complete low-level wire definitions for SunSpec registers:

![Modbus Register Definition Inspector](images/ui_modbus_details.png)

- SunSpec Model ID, 16-bit register offset, and absolute Modbus address.
- Wire datatype (`uint16`, `int16`, `acc32`, `string`) and access level (`R` / `RW`).
- Scale factor register mapping and current power-of-10 exponent.
- Raw unscaled value vs. computed engineering value.
- Complete SunSpec enum symbol dictionary and event/alarm bitfield definitions.

#### 2. Write Value Modal (✏️)
- For writable setpoints: input target numeric values within validated min/max boundaries.
- For writable enums: choose from validated SunSpec dropdown options.
- Executes Modbus function code 6 or 16 with immediate read-back verification.

#### 3. Field Grouping Modal (🔗)
- Merge a field into an existing concept on this device.
- Create a new custom concept identifier and label.
- Ungroup/isolate a field to manage it as an independent standalone entity.
- Value transform: `Direct (No Transform)` or `Invert / Negate (× -1)` for opposite sign conventions.

#### 4. Physical Field Bounds Modal (📏)
- Set custom minimum, maximum, and slider resolution step increments.
- Invalid writes outside bounds are rejected by the proxy.
- Toggle **Apply across all devices of this type** to replicate limits across peer hardware (e.g. all batteries).

---

## 7. Telemetry Comparison Tool (`⚡ Compare Telemetry`)

Compares live polled Modbus registers directly against MQTT push messages to identify mapping errors, scaling issues, or sign conflicts.

![Grouped Registers & Telemetry Comparison Tool](images/ui_telemetry_comparison.png)

### Filter Tabs
- **⚠️ Discrepancies**: Concepts where Modbus and MQTT streams diverge.
- **💡 Suggestions**: Unmapped pairings detected by the correlation engine.
- **Multi-Source**: All concepts backed by two or more active streams.
- **Matches**: Fields with verified cross-protocol agreement.
- **All Groups**: Complete inventory of all grouped concepts.

### Agreement Classifications

| Status Badge | Meaning | Typical Root Cause |
| :--- | :--- | :--- |
| `EXACT` | Values match within strict numerical tolerance ($< 1\%$). | Verified agreement. |
| `CLOSE` | Minor delta ($1\text{--}5\%$). | Polling latency during fast load transitions. |
| `POLARITY_MISMATCH` | Equal magnitude, opposite sign ($+X$ vs $-X$). | Inverter perspective vs. utility meter perspective. |
| `SCALE_MISMATCH` | Differ by an exact multiple of 10 or 1000. | Scale factor register error or unit mismatch. |
| `UNIT_MISMATCH` | Incompatible engineering units ($W$ vs $V$). | Incorrect register assigned to group. |
| `DIVERGENT` | Values differ by $> 10\%$ with no mathematical pattern. | Telemetry mismatch or wrong register mapping. |

### Comparison Tools
- **Sync Sample**: Synchronously queries Modbus and latches the next MQTT packet within $50\text{ ms}$ to eliminate polling skew.
- **Fix Polarity**: Resolves sign mismatches by selecting **+ Positive Convention**, **- Negative Convention**, or **Keep Raw**.
- **Suggestions Engine**: Recommends high-covariance register pairings ($\ge 85\%$ or $\ge 65\%$ confidence) with one-click approval or dismissal.
- **Unmapped Protobuf Detector**: Lists undocumented MQTT tags and wire channels observed on the bus for reverse engineering.

---

## 8. Safety Policy & Protected Registers (`🔒 Safety Policy`)

SunSpec specifies certain registers as read/write (`RW`) that are hazardous to modify on active grid-tied systems.

![Safety Policy and Protected Modbus Registers](images/ui_safety_policy.png)

Protected parameters include:
- Anti-islanding disconnect thresholds (`inverter.EIconfig.IslandEna`).
- Grid trip voltage and frequency limits (`V_Trip_Max`, `Hz_Trip_Min`).
- Factory battery capacity calibration and cell balancing constants.

> [!CAUTION]
> Protected registers **cannot be unlocked via the Web UI or REST API**. To customize restrictions out-of-band in the Home Assistant Add-on, configure `blocked_fields` (positive block overrides) and `unblocked_fields` (negative unblock overrides) in the **Add-on Configuration** tab and restart. For standalone installations, edit `config/blocked_fields.yaml` (or set `blocked_fields` / `unblocked_fields` in `config/pwrcell.yaml`).

---

## 9. Home Assistant Discovery & Export Drawer (Footer)

The persistent bottom drawer controls MQTT Discovery publishing to Home Assistant:

- **Preview MQTT Discovery**: Inspects live JSON discovery payloads and topic structures before publishing:

![Home Assistant MQTT Discovery Preview Modal](images/ui_mqtt_preview.png)

- **Save to ha_config.yaml**: Persists staged entities to `/config/ha_config.yaml` (`/addon_configs/<slug>/ha_config.yaml` on Home Assistant, or `config/ha_config.yaml` standalone). The MQTT bridge dynamically reloads and publishes discovery without restarting the add-on.
- **Reset to Defaults**: Restores the recommended baseline from `config/ha_default_config.yaml` and clears custom overrides.
- **Clean Stale MQTT**: Sweeps the broker for orphaned `homeassistant/+/pwrcell_*` discovery topics and purges deleted entities from Home Assistant.
- **Export Defaults / Mappings**: Generates sanitized YAML files (`ha_default_config.yaml` or `groupings.yaml`) to contribute improvements back to the upstream repository.

---

## 10. Architecture Summary

```mermaid
flowchart LR
    DEV["PWRcell Hardware<br/>(Inverter, Battery, PV Links)"] -->|SSH Tunnel| BCN["REbus Beacon"]
    BCN -->|Modbus TCP 502| POL["Poller & Set-Cover Solver"]
    BCN -->|MQTT Protobuf| CORR["Correlator & Concept Registry"]
    POL --> STORE["Unified StateStore"]
    CORR --> STORE
    STORE -->|SSE /api/stream| UI["Web Explorer UI"]
    STORE -->|MQTT Discovery| HA["Home Assistant"]
```

1. **Dual Ingestion**: High-frequency proprietary MQTT push streams combined with typed SunSpec Modbus TCP register polling.
2. **Unified StateStore**: Coordinates scale conversions, enum translations, and concept grouping.
3. **Reactive UI**: Real-time browser updates driven entirely via Server-Sent Events (SSE).

---

## 11. Mobile & Home Assistant Companion App Layout

The Web Explorer adapts dynamically across desktop, tablet (`<= 1024px`), and mobile (`<= 768px`) viewports—including the narrow WebView used inside the Home Assistant mobile app Ingress panel (`360px`–`430px` wide) with `viewport-fit=cover` safe-area support:

- **Off-Canvas Device Drawer (`<= 1024px`)**: The device sidebar collapses into a slide-over drawer triggered from **☰ Devices** in the top header or **Devices ▾** in the device banner, and closes automatically after selecting a device.
- **Compact Header & Telemetry Grid (`<= 768px`)**: Live power metrics arrange into a 2-column grid with full-width **Mode** control, while global tools (**Compare Telemetry**, **Suggestions**, **Safety Policy**, **Sync Config**) tuck under **⚙️ Tools** with a connection dot and suggestions indicator.
- **Mobile Field Cards & Controls**: Data table rows stack into touch-friendly cards with horizontally scrollable filter pills, collapsible display **Options**, a **Sort** selector synced with the sort status bar, and non-clipping card action menus.
- **Sticky Compact Footer**: Keeps the selected entity counter and **Save to ha_config.yaml** anchored at the bottom while secondary actions (**Preview MQTT Discovery**, **Export Defaults**, **Clean Stale MQTT**, **Reset to Defaults**) expand upward via **More ▴**.
- **Responsive Modals**: Comparison, Modbus Details, Write Value, Bounds, Grouping, Safety Policy, Re-scan, and Export modals automatically resize to the viewport with single-column grids and stacked cards.

### Running Browser UI Tests Locally

Install the optional Playwright dev dependencies and run the desktop/tablet/mobile UI suite against the mock server:

```bash
.venv/bin/python3 -m pip install -r requirements-dev.txt
.venv/bin/python3 -m playwright install chromium
PWRCELL_REQUIRE_BROWSER_TESTS=1 .venv/bin/python3 -m unittest tests/test_ui_browser.py -v
```

---

## 12. Battery Health View & Opt-In BMS Calibration

Click **🔋 Battery Health** in the top header (or under **⚙️ Tools** on mobile) to switch from the Field Explorer into the dedicated battery diagnostics view:

- **Pack Diagnostic Summary**: Displays an overall health badge (`Healthy & Balanced`, `Watch Skew / Thermal Gradient`, or `Attention Needed`), State of Health, Effective vs. Nameplate Capacity, Pack Cell Skew (`mV`), Module Voltage & Temperature Spreads (`temperature_delta`, toggleable between `°C` and `°F`), Lifetime Throughput / DC Round-Trip Efficiency / Equivalent Cycles, and Target SoC + ETA.
- **Dynamic Module Table**: Automatically lists every discovered module (`1..N`) from SunSpec Models `804` and `64252` with SoH, SoC, Module Voltage (Δ from mean), Cell Voltage Avg/Min/Max, Intra-Module Skew badge, Temperature Avg/Min/Max, and Intra-Module ΔT.
- **Opt-In BMS Calibration**:
  - Disabled by default; toggle **Enable BMS Calibration (Opt-In)** to expose native Home Assistant calibration entities via MQTT Discovery (`Start` / `Abort` buttons, state/due/pre-flight sensors, and threshold/current/discharge-mode config entities). Disabling safely aborts any active cycle, restores hardware setpoints, and removes the calibration discovery topics.
  - **Fail-Safe Persistence**: State is saved atomically in `battery_calibration.json` with a SHA-256 checksum and `.bak` backup. Corrupt files are quarantined and automatically recovered; active cycles that exceed 24 hours, lack a valid snapshot, or have invalid timestamps automatically restore snapshotted settings or run hardware safety repairs (`SoCMin`/`SoCRsvMin` floor `15%`, `AChaMax >= 15 A`, `SELL → CLEAN_BACKUP`).
  - **Safety Interlocks**: Checks pre-flight readiness (`GRID_CONNECTED`, min module temp above threshold), serializes to one cabinet at a time, aborts immediately on `ISLANDED*` grid outages to `PRIORITY_BACKUP` (`100%` max reserve), supports Zero-Export `SELF_SUPPLY` discharge mode, and optionally locks external MQTT setpoint writes while active.
- **HA Dashboard YAML Generator**: Click **📋 HA Dashboard YAML** to generate a ready-to-paste **100% stock-card** Lovelace `sections` view (zero HACS cards) pre-filled with your exact MQTT Discovery entity IDs, discovered module count, and chosen `°C`/`°F` unit.
- **Optional Notification Blueprint**: Import `blueprints/automation/pwrcell_battery_health_notifications.yaml` into Home Assistant for phase-transition alerts and daily health-check reminders.

