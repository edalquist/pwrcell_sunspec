"""Comprehensive unit tests for opt-in fail-safe BMS battery calibration state machine."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pwrcell.bridge import HomeAssistantBridge
from pwrcell.calibration import (
    BatteryCalibrationManager,
    CalibrationState,
    CalibrationStateStore,
    _canonical_checksum,
    sanitize_config,
)
from pwrcell.state import FieldSource, StateStore


class _FakeControls:
    """In-memory mock ControlDispatcher recording every write and updating StateStore."""

    def __init__(self, store: StateStore, bat_sn: str, inv_sn: str):
        self.store = store
        self.bat_sn = bat_sn
        self.inv_sn = inv_sn
        self.writes: list[tuple[str, object, str | None]] = []

    def write_field(self, field_key: str, new_value, device_sn: str | None = None):
        self.writes.append((field_key, new_value, device_sn))
        sn = device_sn or self.bat_sn
        if field_key.startswith("battery.battery."):
            pt = field_key.split(".")[-1]
            self.store.set_field(sn, pt, value=float(new_value), sub_group="battery", model_id=802, access="RW")
        return new_value

    def set_system_mode(self, mode):
        self.writes.append(("SysMd", mode, None))
        self.store.set_field(self.inv_sn, "system_mode", value=mode, source=FieldSource.MQTT_PUSH, sub_group="live")
        return 0


class TestBatteryCalibrationManager(unittest.TestCase):
    """Test calibration FSM lifecycle, opt-in MQTT discovery, write locking, and fail-safe recovery."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self._grouping_patch = mock.patch(
            "pwrcell.grouping.get_default_grouping_config_path",
            return_value=self.tmp / "custom_groupings.yaml",
        )
        self._grouping_patch.start()
        self.state_file = self.tmp / "battery_calibration.json"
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
        self.controls = _FakeControls(self.store, self.bat_sn, self.inv_sn)
        self._seed_devices()
        self.mgr = BatteryCalibrationManager(
            self.store,
            self.controls,
            state_path=self.state_file,
            clock=lambda: self.now,
        )

    def tearDown(self):
        self._grouping_patch.stop()
        self.tmp_dir.cleanup()

    def _seed_devices(self):
        self.store.set_field(self.bat_sn, "SoC", value=80.0, units="%", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "SoH", value=90.0, units="%", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "SoCMin", value=15.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "SoCMax", value=100.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "SoCRsvMin", value=15.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "SoCRsvMax", value=85.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "AChaMax", value=15.0, units="A", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "ADisChaMax", value=35.0, units="A", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "State", value="STANDBY", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "St", value="READY", sub_group="REbus_status", model_id=64207)
        self.store.set_field(self.bat_sn, "ModTmpMin", value=18.0, units="°C", sub_group="lithium_ion_string", model_id=804)
        self.store.set_field(self.bat_sn, "battery_power_w", value=0.0, units="W", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.store.set_field(self.bat_sn, "storage_discharged_energy_wh", value=100_000.0, units="Wh", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.store.set_field(self.inv_sn, "system_mode", value="CLEAN_BACKUP", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.store.set_field(self.inv_sn, "inverter_state_name", value="GRID_CONNECTED", source=FieldSource.MQTT_PUSH, sub_group="live")

    def test_opt_in_disabled_by_default_and_blocks_start(self):
        self.assertFalse(self.mgr.enabled)
        ok, reason = self.mgr.start_calibration(self.bat_sn)
        self.assertFalse(ok)
        self.assertIn("disabled", reason.lower())

        # Bridge must NOT publish calibration entities when disabled
        client = mock.MagicMock()
        client.state = self.store
        client.calibration = self.mgr
        client.config = None
        bridge = HomeAssistantBridge(client=client, published_topics_path=self.tmp / ".ha_topics.json")
        bridge._mqttc = mock.MagicMock()
        bridge.selected_field_keys = []
        bridge._selected_set = set()
        bridge.publish_discovery()
        pub_topics = [c.args[0] for c in bridge._mqttc.publish.call_args_list if c.args[1]]
        self.assertFalse(any("health_check" in t for t in pub_topics))

        # Enabling publishes calibration discovery topics
        self.mgr.set_enabled(True)
        bridge.publish_discovery()
        pub_topics_on = [c.args[0] for c in bridge._mqttc.publish.call_args_list if c.args[1]]
        self.assertTrue(any("button/" in t and "start_health_check" in t for t in pub_topics_on))
        self.assertTrue(any("sensor/" in t and "health_check_state" in t for t in pub_topics_on))
        self.assertTrue(any("binary_sensor/" in t and "health_check_due" in t for t in pub_topics_on))

        # Disabling clears them (empty retained payload)
        bridge._mqttc.publish.reset_mock()
        self.mgr.set_enabled(False)
        bridge.publish_discovery()
        cleared = [c.args[0] for c in bridge._mqttc.publish.call_args_list if c.args[1] == ""]
        self.assertTrue(any("start_health_check" in t for t in cleared))

    def test_happy_path_full_cycle_and_snapshot_restore(self):
        self.mgr.set_enabled(True)
        self.mgr.tick()  # anchors baseline at 100_000 Wh

        ok, _ = self.mgr.start_calibration(self.bat_sn)
        self.assertTrue(ok)
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.DISCHARGING.value)
        self.assertEqual(self.store.get_device(self.bat_sn).fields["battery.battery.SoCMin"].value, 2.0)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "SELL")

        # Hit bottom cutoff (SoC < 5% + DISCONNECTED for 60s)
        self.store.set_field(self.bat_sn, "SoC", value=2.0, units="%", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "St", value="DISCONNECTED", sub_group="REbus_status", model_id=64207)
        self.mgr.tick()
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.DISCHARGING.value)
        self.now += 65.0
        self.mgr.tick()
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.RESTING.value)
        self.assertEqual(self.store.get_device(self.bat_sn).fields["battery.battery.AChaMax"].value, 0.0)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "SELF_SUPPLY")

        # Advance past 60m rest
        self.now += 3601.0
        self.mgr.tick()
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.RECHARGING.value)
        self.assertEqual(self.store.get_device(self.bat_sn).fields["battery.battery.SoCMin"].value, 15.0)
        self.assertEqual(self.store.get_device(self.bat_sn).fields["battery.battery.SoCRsvMax"].value, 100.0)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "PRIORITY_BACKUP")

        # Enter TOP_BALANCING (> 99.4%)
        self.store.set_field(self.bat_sn, "SoC", value=99.6, units="%", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "storage_discharged_energy_wh", value=120_000.0, units="Wh", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.mgr.tick()
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.TOP_BALANCING.value)

        # Complete via STANDBY for 5 min with taper power in [-250, 50]
        self.store.set_field(self.bat_sn, "State", value="STANDBY", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "battery_power_w", value=-40.0, units="W", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.mgr.tick()
        self.now += 305.0
        self.mgr.tick()

        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.IDLE.value)
        # Exact snapshot restored
        bat_f = self.store.get_device(self.bat_sn).fields
        self.assertEqual(bat_f["battery.battery.SoCMin"].value, 15.0)
        self.assertEqual(bat_f["battery.battery.SoCRsvMin"].value, 15.0)
        self.assertEqual(bat_f["battery.battery.SoCRsvMax"].value, 85.0)
        self.assertEqual(bat_f["battery.battery.AChaMax"].value, 15.0)
        self.assertEqual(bat_f["battery.battery.ADisChaMax"].value, 35.0)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "CLEAN_BACKUP")

        # Counters reset on completion
        status = self.mgr.get_status(self.bat_sn)
        self.assertEqual(status["discharged_since_kwh"], 0.0)
        self.assertEqual(status["days_since_last_check"], 0.0)
        self.assertEqual(len(status["history"]), 1)
        self.assertEqual(status["history"][0]["outcome"], "completed")

    def test_grid_outage_abort_and_manual_abort(self):
        self.mgr.set_enabled(True)
        self.mgr.tick()
        self.store.set_field(self.bat_sn, "storage_discharged_energy_wh", value=150_000.0, units="Wh", source=FieldSource.MQTT_PUSH, sub_group="live")

        ok, _ = self.mgr.start_calibration(self.bat_sn)
        self.assertTrue(ok)
        # Grid outage -> PRIORITY_BACKUP + 100% max reserve, counter NOT reset
        self.store.set_field(self.inv_sn, "inverter_state_name", value="ISLANDED", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.mgr.tick()
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.IDLE.value)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "PRIORITY_BACKUP")
        self.assertEqual(self.store.get_device(self.bat_sn).fields["battery.battery.SoCRsvMax"].value, 100.0)
        self.assertEqual(self.mgr.get_status(self.bat_sn)["discharged_since_kwh"], 50.0)
        self.assertEqual(self.mgr.get_status(self.bat_sn)["history"][-1]["outcome"], "outage_aborted")

        # Recover grid, start again, manual abort -> restores snapshot, counter NOT reset
        self.store.set_field(self.inv_sn, "inverter_state_name", value="GRID_CONNECTED", source=FieldSource.MQTT_PUSH, sub_group="live")
        ok, _ = self.mgr.start_calibration(self.bat_sn)
        self.assertTrue(ok)
        ok_ab, _ = self.mgr.abort_calibration(self.bat_sn)
        self.assertTrue(ok_ab)
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.IDLE.value)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "PRIORITY_BACKUP")
        self.assertEqual(self.mgr.get_status(self.bat_sn)["discharged_since_kwh"], 50.0)
        self.assertEqual(self.mgr.get_status(self.bat_sn)["history"][-1]["outcome"], "aborted")

    def test_preflight_blocks_cold_battery_and_non_grid_connected(self):
        self.mgr.set_enabled(True)
        self.store.set_field(self.bat_sn, "ModTmpMin", value=10.0, units="°C", sub_group="lithium_ion_string", model_id=804)
        ok, reason = self.mgr.check_preflight(self.bat_sn)
        self.assertFalse(ok)
        self.assertIn("temp", reason.lower())

        self.store.set_field(self.bat_sn, "ModTmpMin", value=18.0, units="°C", sub_group="lithium_ion_string", model_id=804)
        self.store.set_field(self.inv_sn, "inverter_state_name", value="STANDBY", source=FieldSource.MQTT_PUSH, sub_group="live")
        ok, reason = self.mgr.check_preflight(self.bat_sn)
        self.assertFalse(ok)
        self.assertIn("STANDBY", reason)

    def test_external_write_lock_blocks_during_active_cycle(self):
        self.mgr.set_enabled(True)
        self.assertFalse(self.mgr.is_external_write_locked(self.inv_sn, "inverter.compound.system_mode"))
        self.mgr.start_calibration(self.bat_sn)
        self.assertTrue(self.mgr.is_external_write_locked(self.inv_sn, "inverter.compound.system_mode"))
        self.assertTrue(self.mgr.is_external_write_locked(self.bat_sn, "battery.battery.SoCRsvMin"))
        self.assertFalse(self.mgr.is_external_write_locked(self.bat_sn, "battery.battery.WHRtg"))

        # Verify bridge enforces the lock
        client = mock.MagicMock()
        client.state = self.store
        client.calibration = self.mgr
        client.controls = self.controls
        client.config = None
        bridge = HomeAssistantBridge(client=client, published_topics_path=self.tmp / ".ha_topics.json")
        self.controls.writes.clear()
        bridge._execute_command_async("inverter.compound.system_mode", "CLEAN_BACKUP", self.inv_sn)
        self.assertEqual(len(self.controls.writes), 0)

        self.mgr.abort_calibration(self.bat_sn)
        self.assertFalse(self.mgr.is_external_write_locked(self.inv_sn, "inverter.compound.system_mode"))

    def test_persistence_corruption_quarantine_and_bak_recovery(self):
        # First save creates valid primary; second save rotates primary -> .bak
        self.mgr.set_enabled(True)
        self.mgr.update_config(self.bat_sn, {"usage_threshold_kwh": 600.0})
        bak_path = self.state_file.with_name(self.state_file.name + ".bak")
        self.assertTrue(bak_path.exists())

        # Corrupt primary JSON
        self.state_file.write_text("{corrupt truncated", encoding="utf-8")
        reloaded = CalibrationStateStore(path=self.state_file, clock=lambda: self.now)
        data, issues, recovered = reloaded.load()
        self.assertTrue(recovered)
        self.assertTrue(data["enabled"])
        self.assertTrue(any("bak" in i.lower() for i in issues))
        corrupt_files = [p for p in self.tmp.iterdir() if ".corrupt." in p.name]
        self.assertEqual(len(corrupt_files), 1)

        # Corrupt BOTH primary and .bak -> clean defaults, no exception
        self.state_file.write_text("not json at all", encoding="utf-8")
        bak_path.write_text('{"schema_version": 1, "checksum": "bad", "data": {}}', encoding="utf-8")
        data2, _issues2, recovered2 = reloaded.load()
        self.assertTrue(recovered2)
        self.assertFalse(data2["enabled"])
        self.assertEqual(data2["batteries"], {})

    def test_checksum_tamper_and_param_clamping(self):
        self.mgr.set_enabled(True)
        doc = json.loads(self.state_file.read_text(encoding="utf-8"))
        doc["data"]["enabled"] = False  # tamper without updating checksum
        self.state_file.write_text(json.dumps(doc), encoding="utf-8")
        store = CalibrationStateStore(path=self.state_file, clock=lambda: self.now)
        _data, issues, recovered = store.load()
        self.assertTrue(recovered)
        self.assertTrue(any("checksum" in i.lower() for i in issues))

        sanitized = sanitize_config({
            "usage_threshold_kwh": float("nan"),
            "max_interval_days": 99999,
            "calibration_current_a": -5,
            "discharge_mode": "SAFETY_SHUTDOWN",
            "min_module_temp_c": "invalid",
            "ocv_rest_minutes": 1000,
        })
        self.assertEqual(sanitized["usage_threshold_kwh"], 450.0)
        self.assertEqual(sanitized["max_interval_days"], 365.0)
        self.assertEqual(sanitized["calibration_current_a"], 5.0)
        self.assertEqual(sanitized["discharge_mode"], "SELL")
        self.assertEqual(sanitized["min_module_temp_c"], 15.0)
        self.assertEqual(sanitized["ocv_rest_minutes"], 240.0)

    def test_recovery_corrupt_snapshot_runs_hardware_safety_repair(self):
        # Put live hardware in stranded calibration override state
        self.store.set_field(self.bat_sn, "SoCMin", value=2.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "SoCRsvMin", value=2.0, units="%", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.bat_sn, "AChaMax", value=0.0, units="A", sub_group="battery", model_id=802, access="RW")
        self.store.set_field(self.inv_sn, "system_mode", value="SELL", source=FieldSource.MQTT_PUSH, sub_group="live")

        data = {
            "enabled": True,
            "batteries": {
                self.bat_sn: {
                    "state": CalibrationState.DISCHARGING.value,
                    "config": sanitize_config({}),
                    "started_at": self.now - 100,
                    "phase_started_at": self.now - 100,
                    "rest_deadline": None,
                    "snapshot": None,  # missing snapshot!
                    "last_health_check": None,
                    "baseline_discharged_wh": 50_000.0,
                    "pre_metrics": None,
                    "status_detail": "",
                    "history": [],
                }
            },
        }
        envelope = {
            "schema_version": 1,
            "updated_at": self.now,
            "checksum": _canonical_checksum(data),
            "data": data,
        }
        self.state_file.write_text(json.dumps(envelope), encoding="utf-8")

        mgr2 = BatteryCalibrationManager(
            self.store, self.controls, state_path=self.state_file, clock=lambda: self.now
        )
        mgr2.recover_active_states()
        self.assertEqual(mgr2.get_state(self.bat_sn), CalibrationState.IDLE.value)
        bat_f = self.store.get_device(self.bat_sn).fields
        self.assertEqual(bat_f["battery.battery.SoCMin"].value, 15.0)
        self.assertEqual(bat_f["battery.battery.SoCRsvMin"].value, 15.0)
        self.assertEqual(bat_f["battery.battery.AChaMax"].value, 15.0)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "CLEAN_BACKUP")

    def test_recovery_stale_24h_cycle_and_disabled_active_state_and_valid_rest_resume(self):
        # 1. Valid RESTING resume within 24h keeps RESTING and honors rest_deadline
        self.mgr.set_enabled(True)
        self.mgr.start_calibration(self.bat_sn)
        self.store.set_field(self.bat_sn, "SoC", value=2.0, units="%", sub_group="battery", model_id=802)
        self.store.set_field(self.bat_sn, "St", value="DISCONNECTED", sub_group="REbus_status", model_id=64207)
        self.mgr.tick()
        self.now += 65.0
        self.mgr.tick()
        self.assertEqual(self.mgr.get_state(self.bat_sn), CalibrationState.RESTING.value)

        # Simulate process restart mid-RESTING
        mgr_resume = BatteryCalibrationManager(
            self.store, self.controls, state_path=self.state_file, clock=lambda: self.now
        )
        mgr_resume.recover_active_states()
        self.assertEqual(mgr_resume.get_state(self.bat_sn), CalibrationState.RESTING.value)

        # 2. > 24h stale cycle triggers automated recovery back to IDLE
        self.now += 90_000.0
        mgr_resume.recover_active_states()
        self.assertEqual(mgr_resume.get_state(self.bat_sn), CalibrationState.IDLE.value)
        self.assertEqual(self.store.get_device(self.inv_sn).fields["inverter.live.system_mode"].value, "CLEAN_BACKUP")

        # 3. Disabled while active in persisted file -> aborts & restores
        mgr_resume.start_calibration(self.bat_sn)
        doc = json.loads(self.state_file.read_text(encoding="utf-8"))
        doc["data"]["enabled"] = False
        doc["checksum"] = _canonical_checksum(doc["data"])
        self.state_file.write_text(json.dumps(doc), encoding="utf-8")
        mgr_disabled = BatteryCalibrationManager(
            self.store, self.controls, state_path=self.state_file, clock=lambda: self.now
        )
        mgr_disabled.recover_active_states()
        self.assertEqual(mgr_disabled.get_state(self.bat_sn), CalibrationState.IDLE.value)

    def test_baseline_reanchor_when_counter_decreases(self):
        self.mgr.set_enabled(True)
        self.store.set_field(self.bat_sn, "storage_discharged_energy_wh", value=500_000.0, units="Wh", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.assertEqual(self.mgr.get_status(self.bat_sn)["discharged_since_kwh"], 0.0)
        self.store.set_field(self.bat_sn, "storage_discharged_energy_wh", value=510_000.0, units="Wh", source=FieldSource.MQTT_PUSH, sub_group="live")
        self.assertEqual(self.mgr.get_status(self.bat_sn)["discharged_since_kwh"], 10.0)
        # Simulate hardware counter reset / replacement battery bypassing monotonic drop filter
        bat_field = self.store.get_device(self.bat_sn).fields["battery.live.storage_discharged_energy_wh"]
        bat_field.value = 1_000.0
        self.assertEqual(self.mgr.get_status(self.bat_sn)["discharged_since_kwh"], 0.0)
        # Also verify corrupt baseline > current re-anchors cleanly
        self.mgr._ensure_record(self.bat_sn)["baseline_discharged_wh"] = 999_000.0
        self.assertEqual(self.mgr.get_status(self.bat_sn)["discharged_since_kwh"], 0.0)


if __name__ == "__main__":
    unittest.main()
