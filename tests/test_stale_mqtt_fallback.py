"""Tests for staleness-aware Modbus fallback on compound views (e.g. inverter_state)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pwrcell.bridge import HomeAssistantBridge
from pwrcell.state import (
    DEFAULT_MQTT_STALE_FALLBACK_SECONDS,
    FieldSource,
    StateStore,
)


class TestStaleMqttFallback(unittest.TestCase):
    """Verify compound views fall back to fresh Modbus when MQTT push telemetry is stale."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self._grouping_patch = mock.patch(
            "pwrcell.grouping.get_default_grouping_config_path",
            return_value=self.tmp / "custom_groupings.yaml",
        )
        self._grouping_patch.start()
        self.store = StateStore(
            offset_file=self.tmp / ".monotonic_offsets.json",
            mqtt_stale_fallback_seconds=DEFAULT_MQTT_STALE_FALLBACK_SECONDS,
        )
        self.inv_sn = "000100070008"
        self.store.register_device(
            serial_number=self.inv_sn,
            slave_id=8,
            device_type="inverter",
            model_name="PWRcell Inverter",
            manufacturer="Generac",
            supported_models=[102, 64207],
        )

    def tearDown(self):
        self._grouping_patch.stop()
        self.tmp_dir.cleanup()

    def _set_mqtt_state(self, state_name: str, raw_val: int, ts: float):
        with mock.patch("pwrcell.state.time.time", return_value=ts):
            self.store.set_field(
                device_sn=self.inv_sn,
                name="inverter_state_name",
                label="Inverter State",
                description="Live inverter state",
                value=state_name,
                raw_value=raw_val,
                source=FieldSource.MQTT_PUSH,
                sub_group="live",
            )

    def _set_modbus_state(self, raw_val: int, ts: float):
        with mock.patch("pwrcell.state.time.time", return_value=ts):
            self.store.set_field(
                device_sn=self.inv_sn,
                name="St",
                label="REbus State",
                description="REbus operational state",
                value=raw_val,
                raw_value=raw_val,
                model_id=64207,
                model_name="REbus_status",
                source=FieldSource.MODBUS_POLL,
                sub_group="REbus_status",
            )

    def test_fresh_mqtt_preferred_over_modbus(self):
        t0 = 1_700_000_000.0
        self._set_mqtt_state("GRID_CONNECTED", 2080, t0)
        self._set_modbus_state(29968, t0 + 30.0)  # Within 90s staleness window

        view = self.store.get_compound_view("inverter_state", device_sn=self.inv_sn)
        self.assertIsNotNone(view)
        self.assertEqual(view.latest_value, "GRID_CONNECTED")
        self.assertEqual(view.latest_source, FieldSource.MQTT_PUSH.value)
        self.assertFalse(view.mqtt_stale_fallback)
        self.assertFalse(view.to_dict()["mqtt_stale_fallback"])

    def test_stale_mqtt_falls_back_to_fresher_modbus(self):
        t0 = 1_700_000_000.0
        self._set_mqtt_state("GRID_CONNECTED", 2080, t0)
        # 120s later (> 90s threshold), Modbus sees ERROR_REBUS_FAULT (29968)
        self._set_modbus_state(29968, t0 + 120.0)

        view = self.store.get_compound_view("inverter_state", device_sn=self.inv_sn)
        self.assertIsNotNone(view)
        self.assertEqual(view.latest_value, "ERROR_REBUS_FAULT")
        self.assertEqual(view.latest_source, FieldSource.MODBUS_POLL.value)
        self.assertTrue(view.mqtt_stale_fallback)
        self.assertTrue(view.to_dict()["mqtt_stale_fallback"])

        # Same check for ISLANDED (2096)
        self._set_modbus_state(2096, t0 + 135.0)
        view_isl = self.store.get_compound_view("inverter_state", device_sn=self.inv_sn)
        self.assertEqual(view_isl.latest_value, "ISLANDED")
        self.assertEqual(view_isl.latest_source, FieldSource.MODBUS_POLL.value)
        self.assertTrue(view_isl.mqtt_stale_fallback)

    def test_returns_cleanly_to_mqtt_when_fresh_snapshot_arrives(self):
        t0 = 1_700_000_000.0
        self._set_mqtt_state("GRID_CONNECTED", 2080, t0)
        self._set_modbus_state(29968, t0 + 120.0)

        view_stale = self.store.get_compound_view("inverter_state", device_sn=self.inv_sn)
        self.assertTrue(view_stale.mqtt_stale_fallback)
        self.assertEqual(view_stale.latest_value, "ERROR_REBUS_FAULT")

        # Fresh MQTT arrives after reboot recovery
        self._set_mqtt_state("GRID_CONNECTED", 2080, t0 + 125.0)
        view_recovered = self.store.get_compound_view("inverter_state", device_sn=self.inv_sn)
        self.assertFalse(view_recovered.mqtt_stale_fallback)
        self.assertEqual(view_recovered.latest_source, FieldSource.MQTT_PUSH.value)
        self.assertEqual(view_recovered.latest_value, "GRID_CONNECTED")

    def test_bridge_publishes_stale_mqtt_fallback_and_suppresses_fresh_modbus(self):
        client = mock.MagicMock()
        client.state = self.store
        client.config = None

        bridge = HomeAssistantBridge(
            client=client,
            published_topics_path=self.tmp / ".ha_published_topics.json",
        )
        bridge._mqttc = mock.MagicMock()
        bridge.selected_field_keys = [f"{self.inv_sn}:inverter.compound.inverter_state"]
        bridge._selected_set = set(bridge.selected_field_keys)

        t0 = 1_700_000_000.0
        self._set_mqtt_state("GRID_CONNECTED", 2080, t0)
        self._set_modbus_state(29968, t0 + 30.0)

        # Fresh MQTT: Modbus-sourced compound view must still be suppressed by bridge
        fresh_view = self.store.get_compound_view("inverter_state", device_sn=self.inv_sn)
        fresh_view.latest_source = FieldSource.MODBUS_POLL.value
        fresh_view.mqtt_stale_fallback = False
        with mock.patch("pwrcell.grouping.load_custom_groupings", return_value={}):
            bridge._on_compound_update(fresh_view)
        self.assertEqual(bridge._mqttc.publish.call_count, 0)

        # Stale MQTT failover: bridge MUST publish the Modbus fallback value
        self._set_modbus_state(29968, t0 + 120.0)
        stale_view = self.store.get_compound_view("inverter_state", device_sn=self.inv_sn)
        self.assertTrue(stale_view.mqtt_stale_fallback)
        with mock.patch("pwrcell.grouping.load_custom_groupings", return_value={}):
            bridge._on_compound_update(stale_view)

        state_publishes = [
            call.args for call in bridge._mqttc.publish.call_args_list
            if call.args[0].endswith("/state") and call.args[1] == "ERROR_REBUS_FAULT"
        ]
        self.assertTrue(state_publishes, "Expected bridge to publish ERROR_REBUS_FAULT during stale-MQTT fallback")


if __name__ == "__main__":
    unittest.main()
