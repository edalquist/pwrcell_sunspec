"""Home Assistant MQTT Bridge for Generac PWRcell (v3).

Connects to the external Home Assistant MQTT broker, publishes MQTT Discovery
configurations for user-selected entities with modern HA standards, streams state
updates, and handles incoming commands for writable controls.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional

import paho.mqtt.client as mqtt
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from .catalog import get_suggested_precision
from .client import PwrcellClient
from .config import AppConfig, MqttConfig, data_dir
from .ha import (
    collect_compound_member_keys,
    ensure_selected_field_definitions,
    generate_calibration_discovery_payloads,
    generate_discovery_payload,
    generate_gateway_discovery_payload,
    get_default_ha_config_path,
    get_device_info,
    get_matching_selected_entries,
    get_recommended_field_keys,
    is_field_selected,
    is_raw_field_suppressed,
    load_ha_category_overrides,
    load_ha_config,
    qualify_legacy_ha_config,
    ORIGIN_INFO,
)
from .grouping import is_field_excluded_from_mapping, load_custom_groupings
from .mapping import MappingRegistry
from .state import FieldSource, StateField

logger = logging.getLogger(__name__)

DEFAULT_HA_PUBLISHED_TOPICS_FILE = ".ha_published_topics.json"


def get_default_published_topics_path() -> Path:
    return data_dir() / DEFAULT_HA_PUBLISHED_TOPICS_FILE


def format_state_value(value: Any, precision: Optional[int] = None) -> Optional[str]:
    """Format a state value for MQTT publishing, ensuring float precision is clean and avoiding scientific notation."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        import math
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        if abs(value) > 1e12:
            return None
        if precision is not None:
            if precision == 0:
                return str(int(round(value)))
            return f"{value:.{precision}f}"
        if isinstance(value, float):
            rounded = round(value, 6)
            if rounded == int(rounded):
                return str(int(rounded))
            return f"{rounded:.6f}".rstrip("0").rstrip(".")
        return str(value)
    return str(value)


class HomeAssistantBridge:
    """Bridges the PWRcell StateStore to Home Assistant via MQTT Discovery."""

    def __init__(
        self,
        client: PwrcellClient,
        mqtt_config: Optional[MqttConfig] = None,
        discovery_prefix: str = "homeassistant",
        base_topic: str = "pwrcell",
        published_topics_path: Optional[Path] = None,
        stale_timeout: float = 900.0,
        clock: Optional[ Any ] = None,
        ha_config_path: Optional[Path] = None,
    ):
        self.client = client
        self.mqtt_config = mqtt_config or (client.config.mqtt if client.config else MqttConfig())
        self.discovery_prefix = discovery_prefix
        self.base_topic = base_topic
        self.ha_config_path = ha_config_path
        self.published_topics_path = (
            published_topics_path if published_topics_path is not None else get_default_published_topics_path()
        )
        self.stale_timeout = float(stale_timeout)
        self._clock = clock or time.time
        self.selected_field_keys: List[str] = []
        self._selected_set: set[str] = set()
        self.category_overrides: Dict[str, str] = {}
        self._command_topic_to_field: Dict[str, Any] = {}
        self._calibration_cmd_map: Dict[str, Dict[str, Any]] = {}
        self._calibration_payload_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._published_discovery_topics: set[str] = set()
        self._active_compound_keys: set[str] = set()
        self._active_member_keys: set[str] = set()
        self._payload_info_cache: Dict[str, Dict[str, Any]] = {}
        self._device_online_state: Dict[str, str] = {}
        self._mqttc: Optional[mqtt.Client] = None
        self._ha_mqtt_connected: bool = False
        self._ha_disconnected_since: float = 0.0
        self._ha_last_reconnect_attempt: float = 0.0
        self._cmd_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="PwrCellHACmd")
        self._lock = threading.RLock()
        self._running = False

    def _is_device_available(self, dev: Any) -> bool:
        """Return True if device is online, tunnel (if present) is healthy, and data is not stale."""
        if not getattr(dev, "online", True):
            return False
        if self.client.modbus and getattr(self.client.modbus, "tunnel", None) is not None:
            if not self.client.modbus.tunnel.is_active:
                return False
        if not getattr(self.client, "is_mock", False) and getattr(dev, "device_type", None) == "rebus_beacon":
            mb_down = (
                self.client.poller is not None
                and not getattr(self.client.poller, "modbus_connected", True)
            )
            mqtt_down = (
                self.client.mqtt is None
                or (
                    callable(getattr(self.client.mqtt, "is_healthy", None))
                    and not self.client.mqtt.is_healthy()
                )
            )
            if mb_down and mqtt_down:
                return False
        last_seen = getattr(dev, "last_seen", 0.0) or 0.0
        if last_seen > 0.0 and self.stale_timeout > 0.0:
            if (self._clock() - last_seen) > self.stale_timeout:
                return False
        return True

    def get_status(self) -> Dict[str, Any]:
        """Return connectivity status summary for the Home Assistant MQTT bridge."""
        with self._lock:
            return {
                "connected": self._ha_mqtt_connected,
                "running": self._running,
            }

    def _publish_device_availability(self, dev: Any, force: bool = False):
        """Publish per-device online/offline status when changed or forced."""
        if not self._mqttc or not dev:
            return
        clean_sn = dev.serial_number.strip().lower()
        status_str = "online" if self._is_device_available(dev) else "offline"
        with self._lock:
            prev = self._device_online_state.get(clean_sn)
            if not force and prev == status_str:
                return
            self._device_online_state[clean_sn] = status_str
        self._mqttc.publish(f"{self.base_topic}/{clean_sn}/status", status_str, qos=1, retain=True)

    def check_availability(self):
        """Check freshness and transport health across all devices and publish updated availability."""
        for dev in self.client.state.get_devices_snapshot():
            self._publish_device_availability(dev, force=False)

        with self._lock:
            running = self._running
            mqttc = self._mqttc
            connected = self._ha_mqtt_connected
            disconnected_since = self._ha_disconnected_since
            last_attempt = self._ha_last_reconnect_attempt
            now = self._clock()
            should_reconnect = (
                running
                and mqttc is not None
                and not connected
                and disconnected_since > 0.0
                and (now - disconnected_since) >= 60.0
                and (last_attempt == 0.0 or (now - last_attempt) >= 60.0)
                and self.mqtt_config is not None
                and bool(self.mqtt_config.host)
            )
            if should_reconnect:
                self._ha_last_reconnect_attempt = now

        if should_reconnect:
            logger.warning(
                "Home Assistant MQTT broker disconnected for %.0fs; attempting async reconnect to %s:%s",
                now - disconnected_since,
                self.mqtt_config.host,
                self.mqtt_config.port,
            )
            try:
                mqttc.connect_async(self.mqtt_config.host, self.mqtt_config.port)
            except Exception as e:
                logger.warning("Failed triggering HA MQTT async reconnect: %s", e)

    def start(self):
        """Connect to external Home Assistant MQTT broker and publish discovery."""
        with self._lock:
            if self._running:
                return

            # Load selected entities from ha_config.yaml (or default seed), fallback to recommended
            raw_keys = load_ha_config()
            self.selected_field_keys = qualify_legacy_ha_config(raw_keys, self.client.state)
            if not self.selected_field_keys:
                logger.info("No ha_config.yaml found, using recommended default entities")
                self.selected_field_keys = get_recommended_field_keys(self.client.state)
            self._selected_set = set(self.selected_field_keys)
            if self.client.poller:
                self.client.poller.sync_ha_selected_fields(self.selected_field_keys)

            if not self.mqtt_config or not self.mqtt_config.host:
                logger.warning("No Home Assistant MQTT broker configured in config.yaml")
                return

            client_id = self.mqtt_config.client_name or os.environ.get("HOSTNAME") or "pwrcell_ha_bridge"
            self._mqttc = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
            if self.mqtt_config.username:
                self._mqttc.username_pw_set(self.mqtt_config.username, self.mqtt_config.password)

            # Set Last Will and Testament (LWT) for automatic offline status in HA
            status_topic = f"{self.base_topic}/status"
            self._mqttc.will_set(status_topic, payload="offline", qos=1, retain=True)

            self._mqttc.on_connect = self._on_connect
            self._mqttc.on_message = self._on_message
            self._mqttc.on_disconnect = self._on_disconnect

            logger.info("Connecting to Home Assistant MQTT broker on %s:%d as client '%s'", self.mqtt_config.host, self.mqtt_config.port, client_id)
            self._ha_mqtt_connected = False
            self._ha_disconnected_since = self._clock()
            self._mqttc.loop_start()
            try:
                self._mqttc.connect(self.mqtt_config.host, self.mqtt_config.port)
            except Exception as e:
                logger.warning("Initial connection to Home Assistant MQTT broker failed (%s); client loop will retry", e)
                self._ha_disconnected_since = self._clock()
                try:
                    self._mqttc.connect_async(self.mqtt_config.host, self.mqtt_config.port)
                except Exception:
                    pass

            # Subscribe to StateStore updates and compound view updates
            self.client.state.subscribe(self._on_field_update)
            self.client.state.subscribe_compound(self._on_compound_update)
            cal = getattr(self.client, "calibration", None)
            if cal is not None:
                cal.subscribe(self._on_calibration_event)
            self._running = True

    def stop(self):
        """Disconnect from Home Assistant MQTT broker and publish offline status."""
        with self._lock:
            if not self._running:
                self._cmd_executor.shutdown(wait=False)
                return
            self._running = False
            self._ha_mqtt_connected = False
            mqttc = self._mqttc
            self._mqttc = None

        self._cmd_executor.shutdown(wait=False)
        if mqttc:
            try:
                # Publish graceful offline status
                mqttc.publish(f"{self.base_topic}/status", "offline", qos=1, retain=True)
                mqttc.loop_stop()
                mqttc.disconnect()
            except Exception as e:
                logger.debug("Error disconnecting HA MQTT: %s", e)
            logger.info("Home Assistant bridge stopped")

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.ConnectFlags,
        reason_code: ReasonCode,
        properties: Properties,
    ):
        with self._lock:
            self._ha_mqtt_connected = True
            self._ha_disconnected_since = 0.0
        logger.info("Connected to Home Assistant MQTT broker: %s", reason_code)
        # Publish bridge online status and subscribe to Home Assistant birth topic
        client.publish(f"{self.base_topic}/status", "online", qos=1, retain=True)
        client.subscribe(f"{self.discovery_prefix}/status")
        self.publish_discovery()

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.DisconnectFlags,
        reason_code: ReasonCode,
        properties: Properties,
    ):
        with self._lock:
            self._ha_mqtt_connected = False
            if self._ha_disconnected_since == 0.0:
                self._ha_disconnected_since = self._clock()
        logger.warning("Disconnected from Home Assistant MQTT broker: %s", reason_code)

    def reload_config_and_republish(self):
        """Reload selected entities and category overrides from ha_config.yaml and republish discovery."""
        with self._lock:
            prev_set = set(self.selected_field_keys)
        raw_keys = load_ha_config(self.ha_config_path)
        new_selected = qualify_legacy_ha_config(raw_keys, self.client.state)
        new_set = set(new_selected)
        added = sorted(new_set - prev_set)
        removed = sorted(prev_set - new_set)
        self.selected_field_keys = new_selected
        self._selected_set = new_set
        self.category_overrides = load_ha_category_overrides(self.ha_config_path)
        logger.debug(
            "Reloaded HA config from %s: %d selected keys (added=%d %s, removed=%d %s), %d category overrides",
            self.ha_config_path or get_default_ha_config_path(),
            len(self.selected_field_keys),
            len(added),
            added,
            len(removed),
            removed,
            len(self.category_overrides),
        )
        with self._lock:
            self._payload_info_cache.clear()
        if self.client.poller:
            self.client.poller.sync_ha_selected_fields(self.selected_field_keys)
        self.publish_discovery()

    def _load_persisted_published_topics(self) -> set[str]:
        """Load previously published discovery topics from disk."""
        if not self.published_topics_path or not self.published_topics_path.exists():
            return set()
        try:
            with open(self.published_topics_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return set(data)
                if isinstance(data, dict) and "published_topics" in data:
                    return set(data["published_topics"])
        except Exception as e:
            logger.warning("Could not read persisted published topics from %s: %s", self.published_topics_path, e)
        return set()

    def _save_persisted_published_topics(self, topics: set[str]):
        """Save currently published discovery topics to disk."""
        if not self.published_topics_path:
            return
        try:
            self.published_topics_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.published_topics_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(sorted(list(topics)), f, indent=2)
            temp_path.replace(self.published_topics_path)
        except Exception as e:
            logger.warning("Could not write persisted published topics to %s: %s", self.published_topics_path, e)

    def publish_discovery(self):
        """Publish discovery configurations for all selected entities.

        Lock order note: Do not hold self._lock across StateStore calls, MQTT publishes, or file I/O.
        StateStore notifies listeners outside StateStore._lock, and HomeAssistantBridge only acquires
        self._lock briefly to read or swap in-memory topic/selection sets.
        """
        if not self._mqttc:
            return

        with self._lock:
            has_selected = bool(self.selected_field_keys)
        if not has_selected:
            raw_keys = load_ha_config()
            resolved_keys = qualify_legacy_ha_config(raw_keys, self.client.state)
            if not resolved_keys:
                resolved_keys = get_recommended_field_keys(self.client.state)
            with self._lock:
                self.selected_field_keys = resolved_keys
                self._selected_set = set(resolved_keys)

        with self._lock:
            selected_keys = list(self.selected_field_keys)
            selected_set = set(self.selected_field_keys) | set(self._selected_set)
            if not self.category_overrides:
                self.category_overrides = load_ha_category_overrides(self.ha_config_path)
            cat_overrides = dict(self.category_overrides)

        gateway = self.client.state.get_beacon() or self.client.state.get_inverter()
        published_count = 0
        new_command_map: dict[str, Any] = {}
        new_active_compounds: set[str] = set()
        new_active_member_keys: set[str] = set()
        new_payload_cache: dict[str, Dict[str, Any]] = {}
        current_discovery_topics: set[str] = set()
        current_state_topics: set[str] = set()
        pending_legacy_clears: set[str] = set()
        suppressed_payloads: list[tuple[str, Dict[str, Any]]] = []
        persisted_topics = self._load_persisted_published_topics()
        with self._lock:
            previously_published = set(self._published_discovery_topics) | persisted_topics
            self._device_online_state.clear()

        reg = MappingRegistry.get_instance()
        custom_data = load_custom_groupings()
        matched_selected_keys: set[str] = set()

        for dev in self.client.state.get_devices_snapshot():
            sn_clean = dev.serial_number.strip().upper()
            self._publish_device_availability(dev, force=True)
            dev_compounds = 0
            dev_raw = 0
            dev_suppressed = 0

            # 0. Pre-populate metadata for any selected fields (and compound members) not yet polled
            ensure_selected_field_definitions(self.client.state, dev, selected_keys, reg=reg, custom_data=custom_data)

            # 1. Publish selected compound fields
            for c_view in self.client.state.get_compound_views(dev.serial_number):
                if is_field_selected(
                    c_view.key,
                    dev.serial_number,
                    selected_set,
                    getattr(c_view, "mqtt_key", None),
                ):
                    new_active_compounds.add(f"{sn_clean}:{c_view.key}")
                    c_members = collect_compound_member_keys(sn_clean, c_view, reg=reg, custom_data=custom_data)
                    new_active_member_keys.update(c_members)
                    for cand_k in (
                        [c_view.key, c_view.key.replace(".compound.", ".concept.")]
                        + [mk.split(":", 1)[1] for mk in c_members if ":" in mk]
                    ):
                        if f"{sn_clean}:{cand_k}" in selected_set:
                            matched_selected_keys.add(f"{sn_clean}:{cand_k}")
                        if cand_k in selected_set:
                            matched_selected_keys.add(cand_k)

                    payload_info = generate_discovery_payload(
                        c_view,
                        dev,
                        gateway_device=gateway,
                        base_topic=self.base_topic,
                        ha_prefix=self.discovery_prefix,
                        category_overrides=cat_overrides,
                    )
                    new_payload_cache[f"{sn_clean}:{c_view.key}"] = payload_info
                    config_topic = payload_info["config_topic"]
                    config_payload = json.dumps(payload_info["payload"])
                    self._mqttc.publish(config_topic, config_payload, retain=True)
                    current_discovery_topics.add(config_topic)
                    if payload_info.get("state_topic"):
                        current_state_topics.add(payload_info["state_topic"])
                    published_count += 1
                    dev_compounds += 1

                    old_s_topic = payload_info.get("old_sensor_topic")
                    if old_s_topic:
                        pending_legacy_clears.add(old_s_topic)

                    for leg_t in payload_info.get("legacy_config_topics", []):
                        pending_legacy_clears.add(leg_t)

                    cmd_topic = payload_info.get("command_topic")
                    if cmd_topic:
                        new_command_map[cmd_topic] = c_view
                        self._mqttc.subscribe(cmd_topic)

                    if c_view.latest_value is not None:
                        val_str = format_state_value(c_view.latest_value)
                        if val_str is not None:
                            self._mqttc.publish(payload_info["state_topic"], val_str, retain=True)

            # 2. Publish selected raw fields
            for f_key, field in list(dev.fields.items()):
                if is_raw_field_suppressed(
                    sn_clean,
                    f_key,
                    field.compound_key,
                    new_active_compounds,
                    new_active_member_keys,
                    reg=reg,
                    custom_data=custom_data,
                ):
                    # Defer clearing discovery and state topics until after all active entities
                    # are collected so colliding topics are never wiped.
                    dev_suppressed += 1
                    payload_info = generate_discovery_payload(
                        field,
                        dev,
                        gateway_device=gateway,
                        base_topic=self.base_topic,
                        ha_prefix=self.discovery_prefix,
                        category_overrides=cat_overrides,
                    )
                    suppressed_payloads.append((f"{sn_clean}:{f_key}", payload_info))
                    continue

                if is_field_selected(f_key, dev.serial_number, selected_set):
                    matched_selected_keys.update(get_matching_selected_entries(f_key, dev.serial_number, selected_set))
                    payload_info = generate_discovery_payload(
                        field,
                        dev,
                        gateway_device=gateway,
                        base_topic=self.base_topic,
                        ha_prefix=self.discovery_prefix,
                        category_overrides=cat_overrides,
                    )
                    new_payload_cache[f"{sn_clean}:{f_key}"] = payload_info

                    config_topic = payload_info["config_topic"]
                    config_payload = json.dumps(payload_info["payload"])

                    # Publish discovery configuration (retained)
                    self._mqttc.publish(config_topic, config_payload, retain=True)
                    current_discovery_topics.add(config_topic)
                    if payload_info.get("state_topic"):
                        current_state_topics.add(payload_info["state_topic"])
                    published_count += 1
                    dev_raw += 1

                    old_s_topic = payload_info.get("old_sensor_topic")
                    if old_s_topic:
                        pending_legacy_clears.add(old_s_topic)

                    for leg_t in payload_info.get("legacy_config_topics", []):
                        pending_legacy_clears.add(leg_t)

                    # If field is writable, subscribe to its command topic
                    cmd_topic = payload_info.get("command_topic")
                    if cmd_topic:
                        new_command_map[cmd_topic] = field
                        self._mqttc.subscribe(cmd_topic)

                    # Publish initial state if value exists
                    if field.value is not None:
                        self._publish_field_state(field, payload_info, retain=True)

            logger.debug(
                "Discovery for %s (%s): %d compound, %d raw published (%d raw members suppressed)",
                dev.serial_number,
                dev.device_type,
                dev_compounds,
                dev_raw,
                dev_suppressed,
            )

        unmatched_selected = sorted(selected_set - matched_selected_keys)
        if unmatched_selected:
            logger.debug("Discovery unmatched selected keys (%d): %s", len(unmatched_selected), unmatched_selected)

        # 3. Publish opt-in BMS calibration entities when calibration is enabled
        new_cal_cmd_map: Dict[str, Dict[str, Any]] = {}
        new_cal_cache: Dict[str, List[Dict[str, Any]]] = {}
        cal_mgr = getattr(self.client, "calibration", None)
        if cal_mgr is not None and getattr(cal_mgr, "enabled", False):
            for bat in self.client.state.get_devices_by_type("battery"):
                cal_entries = generate_calibration_discovery_payloads(
                    bat,
                    gateway_device=gateway,
                    base_topic=self.base_topic,
                    ha_prefix=self.discovery_prefix,
                )
                new_cal_cache[bat.serial_number.strip().upper()] = cal_entries
                for entry in cal_entries:
                    cfg_t = entry["config_topic"]
                    self._mqttc.publish(cfg_t, json.dumps(entry["payload"]), retain=True)
                    current_discovery_topics.add(cfg_t)
                    if entry.get("state_topic"):
                        current_state_topics.add(entry["state_topic"])
                    cmd_t = entry.get("command_topic")
                    if cmd_t and entry.get("action"):
                        new_cal_cmd_map[cmd_t] = entry
                        self._mqttc.subscribe(cmd_t)
                    published_count += 1
                self._publish_calibration_states(bat.serial_number, cal_entries)

        # 3b. Ensure top-level parent gateway device node (via_device) exists in Home Assistant
        if gateway:
            gw_payload_info = generate_gateway_discovery_payload(
                gateway,
                base_topic=self.base_topic,
                ha_prefix=self.discovery_prefix,
            )
            gw_config_topic = gw_payload_info["config_topic"]
            gw_status = "online" if self._is_device_available(gateway) else "offline"
            gw_sn_lower = gateway.serial_number.strip().lower()
            with self._lock:
                self._device_online_state[gw_sn_lower] = gw_status
            self._mqttc.publish(gw_config_topic, json.dumps(gw_payload_info["payload"]), retain=True)
            self._mqttc.publish(gw_payload_info["state_topic"], gw_status, retain=True)
            current_discovery_topics.add(gw_config_topic)
            if gw_payload_info.get("state_topic"):
                current_state_topics.add(gw_payload_info["state_topic"])
            published_count += 1

        # 4. Safely clear suppressed raw member and legacy discovery topics not claimed in this pass
        for sup_key, s_info in suppressed_payloads:
            s_cfg_topic = s_info["config_topic"]
            s_st_topic = s_info.get("state_topic")
            if s_cfg_topic not in current_discovery_topics:
                self._mqttc.publish(s_cfg_topic, "", retain=True)
            else:
                logger.debug("Skipping suppression config clear on active topic %s (suppressed=%s)", s_cfg_topic, sup_key)
            if s_st_topic:
                if s_st_topic not in current_state_topics:
                    self._mqttc.publish(s_st_topic, "", retain=True)
                else:
                    logger.debug("Skipping suppression state clear on active topic %s (suppressed=%s)", s_st_topic, sup_key)

        for leg_t in sorted(pending_legacy_clears):
            if leg_t not in current_discovery_topics:
                self._mqttc.publish(leg_t, "", retain=True)
            else:
                logger.debug("Skipping legacy config clear on active topic %s", leg_t)

        with self._lock:
            self._command_topic_to_field = new_command_map
            self._calibration_cmd_map = new_cal_cmd_map
            self._calibration_payload_cache = new_cal_cache
            self._active_compound_keys = new_active_compounds
            self._active_member_keys = new_active_member_keys
            self._payload_info_cache = new_payload_cache
            previously_published = set(self._published_discovery_topics) | persisted_topics
            self._published_discovery_topics = set(current_discovery_topics)

        # Unpublish deselected entities by sending empty retained payload to remove from Home Assistant
        removed_topics = previously_published - current_discovery_topics
        for rem_topic in removed_topics:
            logger.info("Removing deselected/orphaned HA MQTT Discovery entity at %s", rem_topic)
            self._mqttc.publish(rem_topic, "", retain=True)

        self._save_persisted_published_topics(current_discovery_topics)
        logger.info("Published %d Home Assistant MQTT Discovery entities (removed %d)", published_count, len(removed_topics))

    def _publish_field_state(self, field: StateField, payload_info: Dict[str, Any], retain: bool = False):
        """Publish state and optional JSON attributes for a field."""
        if field.value is None:
            return

        state_topic = payload_info["state_topic"]
        if getattr(field, "is_bitfield", False):
            flags = field.active_flags if hasattr(field, "active_flags") else (field.value if isinstance(field.value, list) else [])
            state_str = ", ".join(flags) if flags else "NONE"
            self._mqttc.publish(state_topic, state_str, retain=retain)
            attr_topic = payload_info.get("attributes_topic")
            if attr_topic:
                attr_payload = {
                    "raw_value": field.raw_value,
                    "hex_value": f"0x{field.raw_value:04X}" if isinstance(field.raw_value, int) else None,
                    "active_flags": flags,
                    "flag_count": len(flags),
                    "flags": field.flags_dict or {},
                }
                self._mqttc.publish(attr_topic, json.dumps(attr_payload), retain=retain)
        else:
            val_str = format_state_value(field.value)
            if val_str is not None:
                self._mqttc.publish(state_topic, val_str, retain=retain)

    @staticmethod
    def _get_expected_sensor_precision(item: Any, dev: Any, payload_info: Dict[str, Any]) -> Optional[int]:
        """Compute expected suggested_display_precision for a cached sensor discovery payload."""
        if payload_info.get("platform") != "sensor":
            return None
        p_dict = payload_info.get("payload") or {}
        if (
            p_dict.get("device_class") == "enum"
            or getattr(item, "is_enum", False)
            or getattr(item, "is_bitfield", False)
            or getattr(item, "point_type", None) == "string"
        ):
            return None
        if getattr(item, "is_compound", False) or hasattr(item, "concept_key"):
            return getattr(item, "ha_suggested_display_precision", None)

        sf_val = dev.get_scale_factor_value(item) if hasattr(dev, "get_scale_factor_value") else None
        hint = getattr(item, "ha_hint", None)
        hint_prec = getattr(hint, "suggested_display_precision", None) if hint else None
        if sf_val is not None:
            eff_unit = p_dict.get("unit_of_measurement") or (hint.unit_of_measurement if hint else None) or getattr(item, "units", None)
            eff_dclass = p_dict.get("device_class") or (hint.device_class if hint else None)
            return get_suggested_precision(
                eff_unit,
                device_class=eff_dclass,
                point_name=getattr(item, "name", None),
                sf_value=sf_val,
                sf_name=getattr(item, "scale_factor_point", None),
            )
        return hint_prec

    def _is_field_suppressed_by_compound(self, field: StateField) -> bool:
        """Check if a raw field is suppressed because its unified compound view is active."""
        if not field.device_sn:
            return False
        clean_sn = field.device_sn.strip().upper()
        reg = MappingRegistry.get_instance()
        if reg.is_field_ungrouped(field.key):
            return False
        custom_data = load_custom_groupings()
        with self._lock:
            if f"{clean_sn}:{field.key}" in self._active_member_keys:
                return True
            if field.compound_key and f"{clean_sn}:{field.compound_key}" in self._active_compound_keys:
                cid_fk = field.compound_key.split(".")[-1]
                if not is_field_excluded_from_mapping(clean_sn, field.key, cid_fk, custom_data):
                    return True
            selected_snapshot = set(self.selected_field_keys) | set(self._selected_set)
        c_views = self.client.state.get_compound_views(field.device_sn)
        for c_view in c_views:
            cid = getattr(c_view, "concept_key", "") or ""
            if reg.is_field_ungrouped(field.key) or is_field_excluded_from_mapping(clean_sn, field.key, cid, custom_data):
                continue
            m_def = reg.get_by_id(cid)
            is_member = (
                field.key == getattr(c_view, "mqtt_key", None)
                or field.key in getattr(c_view, "modbus_candidates", [])
                or any(getattr(s, "field_key", None) == field.key for s in getattr(c_view, "sources", []))
                or (field.compound_key and c_view.key == field.compound_key)
                or (m_def and (field.key in m_def.mqtt_fields or field.key in m_def.modbus_fields))
            )
            if is_member:
                if is_field_selected(
                    c_view.key,
                    field.device_sn,
                    selected_snapshot,
                    getattr(c_view, "mqtt_key", None),
                ):
                    with self._lock:
                        self._active_compound_keys.add(f"{clean_sn}:{c_view.key}")
                        self._active_member_keys.add(f"{clean_sn}:{field.key}")
                    return True
        return False

    def _on_field_update(self, field: StateField):
        """Called when a field value updates in the StateStore."""
        if not self._mqttc or field.value is None:
            return
        with self._lock:
            selected_snapshot = set(self.selected_field_keys) | set(self._selected_set)
        if not is_field_selected(field.key, field.device_sn, selected_snapshot):
            return
        if self._is_field_suppressed_by_compound(field):
            return

        dev = self.client.state.get_device(field.device_sn)
        if not dev:
            return
        self._publish_device_availability(dev)

        cache_key = f"{dev.serial_number.strip().upper()}:{field.key}"
        with self._lock:
            payload_info = self._payload_info_cache.get(cache_key)
        force_discovery = False
        if payload_info is not None:
            expected_prec = self._get_expected_sensor_precision(field, dev, payload_info)
            if expected_prec is not None and expected_prec != payload_info.get("suggested_display_precision"):
                payload_info = None
                force_discovery = True
        if payload_info is None:
            gateway = self.client.state.get_beacon() or self.client.state.get_inverter()
            payload_info = generate_discovery_payload(
                field,
                dev,
                gateway_device=gateway,
                base_topic=self.base_topic,
                ha_prefix=self.discovery_prefix,
                category_overrides=self.category_overrides,
            )
            with self._lock:
                self._payload_info_cache[cache_key] = payload_info

        config_topic = payload_info["config_topic"]
        with self._lock:
            needs_discovery = force_discovery or (config_topic not in self._published_discovery_topics)
            if needs_discovery:
                self._published_discovery_topics.add(config_topic)
        if needs_discovery:
            config_payload = json.dumps(payload_info["payload"])
            self._mqttc.publish(config_topic, config_payload, retain=True)
            old_s_topic = payload_info.get("old_sensor_topic")
            if old_s_topic:
                self._mqttc.publish(old_s_topic, "", retain=True)
            for leg_t in payload_info.get("legacy_config_topics", []):
                self._mqttc.publish(leg_t, "", retain=True)
            cmd_topic = payload_info.get("command_topic")
            if cmd_topic:
                with self._lock:
                    self._command_topic_to_field[cmd_topic] = field
                self._mqttc.subscribe(cmd_topic)

        self._publish_field_state(field, payload_info, retain=True)

    def _on_compound_update(self, c_view: Any):
        """Called when a compound view updates (only from active/selected source)."""
        if not self._mqttc or c_view.latest_value is None:
            return

        # If MQTT is selected on this compound view, ignore any updates sourced from Modbus
        # UNLESS the compound view explicitly failed over due to stale MQTT telemetry.
        if (
            getattr(c_view, "latest_source", None) != FieldSource.MQTT_PUSH.value
            and getattr(c_view, "mqtt_value", None) is not None
            and not getattr(c_view, "mqtt_stale_fallback", False)
        ):
            from .grouping import load_custom_groupings
            custom_data = load_custom_groupings()
            pref_sources = custom_data.get("preferred_sources", {}) or {}
            c_key = getattr(c_view, "key", "")
            m_id = getattr(c_view, "concept_key", None) or getattr(c_view, "mapping_id", "")
            clean_sn = getattr(c_view, "device_sn", "").strip().upper()
            pref = (
                pref_sources.get(f"{clean_sn}:{m_id}")
                or pref_sources.get(f"{clean_sn}:{c_key}")
                or pref_sources.get(m_id)
                or pref_sources.get(c_key)
            )
            is_modbus_preferred = pref in ("MODBUS", getattr(c_view, "modbus_key", None))
            if not is_modbus_preferred:
                return
        with self._lock:
            selected_snapshot = set(self.selected_field_keys) | set(self._selected_set)
        if not is_field_selected(
            c_view.key,
            c_view.device_sn,
            selected_snapshot,
            getattr(c_view, "mqtt_key", None),
        ):
            return
        clean_sn = c_view.device_sn.strip().upper()
        cache_key = f"{clean_sn}:{c_view.key}"
        c_members = collect_compound_member_keys(clean_sn, c_view)
        with self._lock:
            self._active_compound_keys.add(cache_key)
            self._active_member_keys.update(c_members)
            payload_info = self._payload_info_cache.get(cache_key)
        dev = self.client.state.get_device(c_view.device_sn)
        if not dev:
            return
        self._publish_device_availability(dev)
        gateway = self.client.state.get_beacon() or self.client.state.get_inverter()
        force_discovery = False
        if payload_info is not None:
            expected_prec = self._get_expected_sensor_precision(c_view, dev, payload_info)
            if expected_prec is not None and expected_prec != payload_info.get("suggested_display_precision"):
                payload_info = None
                force_discovery = True
        if payload_info is None:
            payload_info = generate_discovery_payload(
                c_view,
                dev,
                gateway_device=gateway,
                base_topic=self.base_topic,
                ha_prefix=self.discovery_prefix,
                category_overrides=self.category_overrides,
            )
            with self._lock:
                self._payload_info_cache[cache_key] = payload_info

        config_topic = payload_info["config_topic"]
        with self._lock:
            needs_discovery = force_discovery or (config_topic not in self._published_discovery_topics)
            if needs_discovery:
                self._published_discovery_topics.add(config_topic)
        if needs_discovery:
            # Unpublish raw member sensors so HA doesn't keep stale duplicate entities
            cleared_member_topics: list[str] = []
            for mk in sorted(c_members):
                f_key = mk.split(":", 1)[1] if ":" in mk else mk
                if f_key in dev.fields:
                    m_field = dev.fields[f_key]
                    m_payload = generate_discovery_payload(
                        m_field,
                        dev,
                        gateway_device=gateway,
                        base_topic=self.base_topic,
                        ha_prefix=self.discovery_prefix,
                        category_overrides=self.category_overrides,
                    )
                    m_cfg = m_payload["config_topic"]
                    if m_cfg == config_topic:
                        logger.debug(
                            "Skipping raw member discovery clear on colliding compound topic %s (member=%s)",
                            m_cfg,
                            f_key,
                        )
                        continue
                    self._mqttc.publish(m_cfg, "", retain=True)
                    cleared_member_topics.append(m_cfg)
            if cleared_member_topics:
                with self._lock:
                    self._published_discovery_topics.difference_update(cleared_member_topics)

            config_payload = json.dumps(payload_info["payload"])
            self._mqttc.publish(config_topic, config_payload, retain=True)
            old_s_topic = payload_info.get("old_sensor_topic")
            if old_s_topic and old_s_topic != config_topic:
                self._mqttc.publish(old_s_topic, "", retain=True)
            for leg_t in payload_info.get("legacy_config_topics", []):
                if leg_t != config_topic:
                    self._mqttc.publish(leg_t, "", retain=True)
            cmd_topic = payload_info.get("command_topic")
            if cmd_topic:
                with self._lock:
                    self._command_topic_to_field[cmd_topic] = c_view
                self._mqttc.subscribe(cmd_topic)

        state_topic = payload_info["state_topic"]
        val_str = format_state_value(c_view.latest_value)
        if val_str is not None:
            self._mqttc.publish(state_topic, val_str, retain=True)

    def _on_calibration_event(self, event_type: str, payload: Dict[str, Any]):
        """React to BMS calibration opt-in toggle, config updates, and state transitions."""
        if not self._mqttc:
            return
        if event_type == "enabled_changed":
            if self.client.poller:
                self.client.poller.sync_ha_selected_fields(self.selected_field_keys)
            self.publish_discovery()
            return
        sn = payload.get("device_sn")
        if sn:
            with self._lock:
                entries = self._calibration_payload_cache.get(str(sn).strip().upper())
            if entries:
                self._publish_calibration_states(str(sn), entries)

    def _publish_calibration_states(self, device_sn: str, entries: List[Dict[str, Any]]):
        cal_mgr = getattr(self.client, "calibration", None)
        if not self._mqttc or cal_mgr is None:
            return
        status = cal_mgr.get_status(device_sn)
        cfg = status.get("config", {})
        values: Dict[str, Any] = {
            "health_check_state": status.get("state"),
            "discharged_since_health_check": status.get("discharged_since_kwh"),
            "days_since_last_health_check": status.get("days_since_last_check"),
            "health_check_rest_remaining": status.get("rest_remaining_min"),
            "last_health_check": status.get("last_health_check_iso"),
            "health_check_status_detail": status.get("status_detail", ""),
            "health_check_due": "ON" if status.get("due") else "OFF",
            "health_check_preflight_ready": "ON" if status.get("preflight_ready") else "OFF",
            "health_check_usage_threshold": cfg.get("usage_threshold_kwh"),
            "health_check_max_days": cfg.get("max_interval_days"),
            "health_check_current": cfg.get("calibration_current_a"),
            "health_check_discharge_mode": cfg.get("discharge_mode"),
        }
        for entry in entries:
            st_topic = entry.get("state_topic")
            if not st_topic:
                continue
            val = values.get(entry["key"])
            if val is None:
                continue
            val_str = format_state_value(val)
            if val_str is not None:
                self._mqttc.publish(st_topic, val_str, retain=True)

    def _execute_calibration_command_async(self, entry: Dict[str, Any], payload_str: str):
        cal_mgr = getattr(self.client, "calibration", None)
        if cal_mgr is None:
            return
        sn = entry.get("device_sn", "")
        action = entry.get("action", "")
        try:
            if action == "start":
                ok, reason = cal_mgr.start_calibration(sn)
                logger.info("Calibration start command for %s: ok=%s (%s)", sn, ok, reason)
            elif action == "abort":
                ok, reason = cal_mgr.abort_calibration(sn, reason="Aborted via Home Assistant button")
                logger.info("Calibration abort command for %s: ok=%s (%s)", sn, ok, reason)
            elif action.startswith("config:"):
                param = action.split(":", 1)[1]
                val: Any = payload_str
                if param != "discharge_mode":
                    val = float(payload_str)
                cal_mgr.update_config(sn, {param: val})
                logger.info("Updated calibration config %s=%s for %s", param, val, sn)
        except Exception as exc:
            logger.error("Failed executing calibration command %s on %s: %s", action, sn, exc)

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage):
        """Handle incoming command messages on subscribed command topics and HA birth status."""
        topic = msg.topic
        payload_str = msg.payload.decode("utf-8").strip()

        if topic == f"{self.discovery_prefix}/status":
            if payload_str.lower() == "online":
                logger.info("Home Assistant birth message received (%s=online); republishing discovery and states", topic)
                self.publish_discovery()
            return

        if getattr(msg, "retain", False) is True:
            logger.warning("Ignoring retained command message on %s (%s) to prevent replaying stale writes", topic, payload_str)
            return

        logger.info("Received command on %s: %s", topic, payload_str)

        with self._lock:
            cal_entry = self._calibration_cmd_map.get(topic)
            target_field = self._command_topic_to_field.get(topic)

        if cal_entry is not None:
            try:
                self._cmd_executor.submit(self._execute_calibration_command_async, cal_entry, payload_str)
            except RuntimeError:
                self._cmd_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="PwrCellHACmd")
                self._cmd_executor.submit(self._execute_calibration_command_async, cal_entry, payload_str)
            return

        if not target_field:
            logger.warning("No registered field for command topic %s", topic)
            return

        dev_sn = getattr(target_field, "device_sn", None)
        # Offload blocking Modbus write operation to single-worker executor to order commands and avoid freezing Paho's network loop
        try:
            self._cmd_executor.submit(self._execute_command_async, target_field.key, payload_str, dev_sn)
        except RuntimeError:
            self._cmd_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="PwrCellHACmd")
            self._cmd_executor.submit(self._execute_command_async, target_field.key, payload_str, dev_sn)

    def _execute_command_async(self, field_key: str, payload_str: str, device_sn: Optional[str] = None):
        cal_mgr = getattr(self.client, "calibration", None)
        if cal_mgr is not None and cal_mgr.is_external_write_locked(device_sn, field_key):
            logger.warning(
                "Ignored external MQTT command for %s=%s (device=%s) because BMS battery calibration is active and write-locked",
                field_key,
                payload_str,
                device_sn,
            )
            return
        try:
            confirmed_val = self.client.controls.write_field(field_key, payload_str, device_sn=device_sn)
            logger.info("Executed command for %s (device=%s): confirmed=%s", field_key, device_sn, confirmed_val)
        except Exception as e:
            logger.error("Failed executing command for %s (device=%s): %s", field_key, device_sn, e)
