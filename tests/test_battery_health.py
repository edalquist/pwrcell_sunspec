"""Unit tests for derived battery health metrics, module skew, runtime ETA, and HA discovery metadata."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pwrcell.battery_health import BatteryHealthCalculator, expand_derived_dependency_paths
from pwrcell.ha import generate_discovery_payload, is_field_selected
from pwrcell.poller import resolve_paths_to_models
from pwrcell.state import FieldSource, StateStore


class TestBatteryHealthCalculator(unittest.TestCase):
    """Test pack/module derived health sensors and MQTT discovery payloads."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self._grouping_patch = mock.patch(
            "pwrcell.grouping.get_default_grouping_config_path",
            return_value=self.tmp / "custom_groupings.yaml",
        )
        self._grouping_patch.start()
        self.now = 1_700_000_000.0
        self.store = StateStore(offset_file=self.tmp / ".monotonic_offsets.json")
        self.bat_sn = "000100080009"
        self.inv_sn = "000100070008"
        self.store.register_device(
            serial_number=self.bat_sn,
            slave_id=9,
            device_type="battery",
            model_name="PWRcell Battery",
            manufacturer="Generac",
            supported_models=[802, 804, 64207, 64252],
        )
        self.store.register_device(
            serial_number=self.inv_sn,
            slave_id=8,
            device_type="inverter",
            model_name="PWRcell Inverter",
            manufacturer="Generac",
            supported_models=[102, 64207],
        )
        self.fsm_state = "IDLE"
        self.calc = BatteryHealthCalculator(
            self.store,
            calibration_state_provider=lambda _sn: self.fsm_state,
            clock=lambda: self.now,
        )

    def tearDown(self):
        self._grouping_patch.stop()
        self.tmp_dir.cleanup()

    def _populate_battery(self, module_count: int = 6):
        self.store.set_field(self.bat_sn, "WHRtg", value=17100.0, units="Wh", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "SoC", value=80.0, units="%", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "SoH", value=90.0, units="%", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "SoCMin", value=15.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "SoCMax", value=100.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "SoCRsvMin", value=15.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "SoCRsvMax", value=85.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "AChaMax", value=15.0, units="A", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "ADisChaMax", value=35.0, units="A", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "V", value=300.0, units="V", sub_group="REbus_status", model_id=64207)
        self.store.set_field(self.bat_sn, "battery_power_w", value=0.0, units="W", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.store.set_field(self.bat_sn, "storage_charged_energy_wh", value=5_000_000.0, units="Wh", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.store.set_field(self.bat_sn, "storage_discharged_energy_wh", value=4_275_000.0, units="Wh", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.store.set_field(self.bat_sn, "CellVMax", value=3.926, units="V", sub_group="lithium_ion_string", model_id=804)
        self.store.set_field(self.bat_sn, "CellVMin", value=3.900, units="V", sub_group="lithium_ion_string", model_id=804)

        for i in range(1, module_count + 1):
            base_v = 3.900 + i * 0.002
            base_t = 12.0 + i * 0.5  # °C
            self.store.set_field(
                self.bat_sn, "ModSoH", value=92.0 - (i == 3) * 2.0, units="%",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "ModSoC", value=80.0, units="%",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "ModCellVAvg", value=base_v + 0.004, units="V",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "ModCellVMin", value=base_v, units="V",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "ModCellVMax", value=base_v + 0.007 + (i * 0.001), units="V",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "ModCellTmpAvg", value=base_t, units="°C",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "ModCellTmpMin", value=base_t - 0.5, units="°C",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "ModCellTmpMax", value=base_t + 0.5, units="°C",
                sub_group="lithium_ion_string", model_id=804, group_path=f"lithium_ion_string_module.{i}",
            )
            self.store.set_field(
                self.bat_sn, "PackV", value=49.80 + i * 0.05, units="V",
                sub_group="DCB105_warranty", model_id=64252, group_path=f"DCB105_module.{i}",
            )

        self.store.set_field(
            self.inv_sn, "system_mode", value="CLEAN_BACKUP",
            source=FieldSource.MQTT_PUSH, sub_group="live",
        )
        self.store.set_field(
            self.inv_sn, "inverter_state_name", value="GRID_CONNECTED",
            source=FieldSource.MQTT_PUSH, sub_group="live",
        )
        self.store.set_field(
            self.inv_sn, "inverter_max_power_w", value=7600.0, units="W",
            source=FieldSource.MQTT_PUSH, sub_group="live",
        )

    def test_six_module_pack_metrics_and_no_recursion(self):
        self._populate_battery(module_count=6)
        self.calc.attach()

        bat = self.store.get_device(self.bat_sn)
        self.assertEqual(bat.fields["battery.health.cell_voltage_skew"].value, 26)
        self.assertEqual(bat.fields["battery.health.module_voltage_spread"].value, 0.25)
        self.assertEqual(bat.fields["battery.health.module_temperature_spread"].value, 2.5)
        self.assertEqual(bat.fields["battery.health.effective_energy_capacity"].value, 15.39)
        self.assertEqual(bat.fields["battery.health.dc_round_trip_efficiency"].value, 85.5)
        self.assertEqual(bat.fields["battery.health.equivalent_cycles"].value, 250.0)
        self.assertEqual(bat.fields["battery.health.module.1.cell_voltage_skew"].value, 8)
        self.assertEqual(bat.fields["battery.health.module.6.cell_voltage_skew"].value, 13)
        self.assertEqual(bat.fields["battery.health.cell_voltage_skew"].source, FieldSource.COMPUTED)

        snap = self.calc.get_battery_health_snapshot(self.bat_sn)
        self.assertEqual(snap["module_count"], 6)
        self.assertEqual(snap["limiting_module_index"], 3)
        self.assertEqual(snap["health_status"], "watch")  # skew=26 mV >= 25

    def test_three_module_pack_dynamic_discovery(self):
        self._populate_battery(module_count=3)
        self.calc.attach()

        snap = self.calc.get_battery_health_snapshot(self.bat_sn)
        self.assertEqual(snap["module_count"], 3)
        self.assertEqual(snap["module_voltage_spread_v"], 0.1)
        self.assertEqual(snap["module_temperature_spread_c"], 1.0)
        bat = self.store.get_device(self.bat_sn)
        self.assertIn("battery.health.module.3.cell_voltage_skew", bat.fields)
        self.assertNotIn("battery.health.module.4.cell_voltage_skew", bat.fields)

    def test_single_module_spread_is_none(self):
        self._populate_battery(module_count=1)
        self.calc.attach()

        bat = self.store.get_device(self.bat_sn)
        self.assertIsNone(bat.fields["battery.health.module_voltage_spread"].value)
        self.assertIsNone(bat.fields["battery.health.module_temperature_spread"].value)
        self.assertEqual(bat.fields["battery.health.module.1.cell_voltage_skew"].value, 8)

    def test_target_soc_and_runtime_eta(self):
        self._populate_battery(module_count=3)
        self.calc.attach()

        bat = self.store.get_device(self.bat_sn)
        # Idle in CLEAN_BACKUP -> target is min(rsv_max=85, soc_max=100) = 85%
        self.assertEqual(bat.fields["battery.health.target_soc"].value, 85.0)
        self.assertIsNone(bat.fields["battery.health.estimated_runtime"].value)
        self.assertIsNone(bat.fields["battery.health.estimated_target_time"].value)

        # Charging at -3000 W (negative = charging): remaining 5% of 15.39 kWh = 0.7695 kWh -> 0.26 h
        self.store.set_field(self.bat_sn, "battery_power_w", value=-3000.0, units="W", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.assertAlmostEqual(bat.fields["battery.health.estimated_runtime"].value, 0.26, places=2)
        self.assertIsNotNone(bat.fields["battery.health.estimated_target_time"].value)
        self.assertTrue(bat.fields["battery.health.estimated_target_time"].value.endswith("+00:00"))

        # Calibration RECHARGING overrides target to nameplate soc_max (100%)
        self.fsm_state = "RECHARGING"
        self.calc.recompute_device(self.bat_sn, force=True)
        self.assertEqual(bat.fields["battery.health.target_soc"].value, 100.0)

        # Islanded discharging targets nameplate soc_min (15%)
        self.fsm_state = "IDLE"
        self.store.set_field(self.inv_sn, "inverter_state_name", value="ISLANDED", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.store.set_field(self.bat_sn, "battery_power_w", value=2000.0, units="W", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.assertEqual(bat.fields["battery.health.target_soc"].value, 15.0)

    def test_discovery_payload_temperature_delta_timestamp_and_mv_precision(self):
        self._populate_battery(module_count=3)
        self.store.set_field(self.bat_sn, "battery_power_w", value=-2000.0, units="W", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.calc.attach()

        bat = self.store.get_device(self.bat_sn)

        # temperature_delta must NOT be rewritten to temperature
        td_payload = generate_discovery_payload(bat.fields["battery.health.module_temperature_spread"], bat)["payload"]
        self.assertEqual(td_payload["device_class"], "temperature_delta")
        self.assertEqual(td_payload["unit_of_measurement"], "°C")
        self.assertEqual(td_payload["state_class"], "measurement")

        # timestamp must NOT carry state_class, unit, or suggested_display_precision
        ts_payload = generate_discovery_payload(bat.fields["battery.health.estimated_target_time"], bat)["payload"]
        self.assertEqual(ts_payload["device_class"], "timestamp")
        self.assertNotIn("state_class", ts_payload)
        self.assertNotIn("unit_of_measurement", ts_payload)
        self.assertNotIn("suggested_display_precision", ts_payload)

        # mV skew must have precision 0
        skew_payload = generate_discovery_payload(bat.fields["battery.health.cell_voltage_skew"], bat)["payload"]
        self.assertEqual(skew_payload["device_class"], "voltage")
        self.assertEqual(skew_payload["unit_of_measurement"], "mV")
        self.assertEqual(skew_payload["suggested_display_precision"], 0)

        # Wildcard selection matches per-module derived skew
        self.assertTrue(
            is_field_selected(
                "battery.health.module.2.cell_voltage_skew",
                self.bat_sn,
                {"battery.health.module.*.cell_voltage_skew"},
            )
        )

    def test_inverted_partial_readings_yield_none_without_warning(self):
        self._populate_battery(module_count=2)
        self.calc.attach()

        bat = self.store.get_device(self.bat_sn)
        # Simulate mid-poll transient where min > max on both pack and module
        with self.assertNoLogs("pwrcell.state", level="WARNING"):
            self.store.set_field(self.bat_sn, "CellVMax", value=3.800, units="V", sub_group="lithium_ion_string", model_id=804)
            self.store.set_field(self.bat_sn, "CellVMin", value=3.915, units="V", sub_group="lithium_ion_string", model_id=804)
            self.store.set_field(
                self.bat_sn, "ModCellVMax", value=3.800, units="V",
                sub_group="lithium_ion_string", model_id=804, group_path="lithium_ion_string_module.1",
            )
            self.store.set_field(
                self.bat_sn, "ModCellVMin", value=3.915, units="V",
                sub_group="lithium_ion_string", model_id=804, group_path="lithium_ion_string_module.1",
            )
            self.store.set_field(
                self.bat_sn, "ModCellTmpMax", value=10.0, units="°C",
                sub_group="lithium_ion_string", model_id=804, group_path="lithium_ion_string_module.1",
            )
            self.store.set_field(
                self.bat_sn, "ModCellTmpMin", value=15.0, units="°C",
                sub_group="lithium_ion_string", model_id=804, group_path="lithium_ion_string_module.1",
            )

        self.assertIsNone(bat.fields["battery.health.cell_voltage_skew"].value)
        self.assertIsNone(bat.fields["battery.health.module.1.cell_voltage_skew"].value)
        snap = self.calc.get_battery_health_snapshot(self.bat_sn)
        self.assertIsNone(snap["modules"][0]["temp_delta_c"])

    def test_unrelated_inverter_updates_and_unchanged_recompute_do_not_emit_health_events(self):
        self._populate_battery(module_count=2)
        self.calc.attach()

        emitted: list[str] = []
        self.store.subscribe(lambda f: emitted.append(f.key) if f.key.startswith("battery.health.") else None)

        # Unrelated inverter metric must not trigger battery health recomputation
        self.store.set_field(
            self.inv_sn, "_unrelated_metric", value=123.0, units="W",
            source=FieldSource.MQTT_PUSH, sub_group="live",
        )
        self.assertEqual(emitted, [])

        # Recomputing with unchanged underlying metrics must not re-emit field updates
        self.calc.recompute_device(self.bat_sn, force=True)
        self.assertEqual(emitted, [])

    def test_poller_dependency_expansion_for_derived_paths(self):
        self._populate_battery(module_count=2)
        expanded = expand_derived_dependency_paths([
            "battery.health.cell_voltage_skew",
            "battery.health.module_voltage_spread",
            "battery.health.effective_energy_capacity",
        ])
        self.assertIn("battery.lithium_ion_string", expanded)
        self.assertIn("battery.DCB105_warranty", expanded)
        self.assertIn("battery.battery", expanded)

        models = resolve_paths_to_models(
            [
                "battery.health.cell_voltage_skew",
                "battery.health.module_voltage_spread",
                "battery.health.effective_energy_capacity",
            ],
            state_store=self.store,
        )
        self.assertIn("battery", models)
        for expected_mid in (802, 804, 64252):
            self.assertIn(expected_mid, models["battery"])


if __name__ == "__main__":
    unittest.main()
