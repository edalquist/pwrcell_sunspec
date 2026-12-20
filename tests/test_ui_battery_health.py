"""API tests for Battery Health REST endpoints and Lovelace YAML generator."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from pwrcell import mapping as mapping_module
from pwrcell.client import PwrcellClient
from pwrcell.ui.server import create_app


class TestBatteryHealthAPI(unittest.TestCase):
    """Test Battery Health endpoints, opt-in calibration toggling, and Lovelace YAML export."""

    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp_dir.name)
        real_mappings = mapping_module._resolve_mappings_path()
        tmp_mappings = tmp / "telemetry_mappings.yaml"
        if real_mappings.exists():
            shutil.copy(real_mappings, tmp_mappings)

        self._patches = [
            mock.patch("pwrcell.ha.get_default_ha_config_path", return_value=tmp / "ha_config.yaml"),
            mock.patch("pwrcell.bridge.get_default_ha_config_path", return_value=tmp / "ha_config.yaml"),
            mock.patch("pwrcell.bridge.get_default_published_topics_path", return_value=tmp / ".ha_published_topics.json"),
            mock.patch("pwrcell.grouping.get_default_grouping_config_path", return_value=tmp / "custom_groupings.yaml"),
            mock.patch("pwrcell.mapping._resolve_mappings_path", return_value=tmp_mappings),
            mock.patch("pwrcell.calibration.get_default_calibration_state_path", return_value=tmp / "battery_calibration.json"),
        ]
        for p in self._patches:
            p.start()
        mapping_module.MappingRegistry._instance = None

        self.client = PwrcellClient(is_mock=True)
        self.client.start()
        self.app = create_app(self.client)
        self.test_client = self.app.test_client()
        self.bat_sn = self.client.state.get_battery().serial_number

    def tearDown(self):
        self.client.stop()
        for p in reversed(self._patches):
            p.stop()
        mapping_module.MappingRegistry._instance = None
        self._tmp_dir.cleanup()

    def test_get_battery_health_returns_mock_pack_and_modules(self):
        res = self.test_client.get("/api/battery_health")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertFalse(data["calibration_enabled"])
        self.assertGreaterEqual(len(data["batteries"]), 1)
        bat = data["batteries"][0]
        self.assertEqual(bat["serial_number"], self.bat_sn)
        self.assertGreaterEqual(bat["health"]["module_count"], 1)
        self.assertFalse(bat["calibration"]["enabled"])

    def test_opt_in_calibration_toggle_config_and_start_blocked_when_disabled(self):
        # Start rejected while disabled
        res_block = self.test_client.post(f"/api/battery_health/{self.bat_sn}/calibration/start")
        self.assertEqual(res_block.status_code, 400)

        # Invalid enabled payload
        res_bad = self.test_client.post("/api/battery_health/calibration/enabled", json={"enabled": "yes"})
        self.assertEqual(res_bad.status_code, 400)

        # Enable calibration
        res_on = self.test_client.post("/api/battery_health/calibration/enabled", json={"enabled": True})
        self.assertEqual(res_on.status_code, 200)
        self.assertTrue(res_on.get_json()["enabled"])

        # Update config with out-of-range values -> sanitized safely
        res_cfg = self.test_client.post(
            f"/api/battery_health/{self.bat_sn}/calibration/config",
            json={"usage_threshold_kwh": 99999, "calibration_current_a": 2, "discharge_mode": "SELF_SUPPLY"},
        )
        self.assertEqual(res_cfg.status_code, 200)
        cfg = res_cfg.get_json()["config"]
        self.assertEqual(cfg["usage_threshold_kwh"], 5000.0)
        self.assertEqual(cfg["calibration_current_a"], 5.0)
        self.assertEqual(cfg["discharge_mode"], "SELF_SUPPLY")

        # Abort when idle returns 400
        res_ab = self.test_client.post(f"/api/battery_health/{self.bat_sn}/calibration/abort")
        self.assertEqual(res_ab.status_code, 400)

        # Disable cleanly
        res_off = self.test_client.post("/api/battery_health/calibration/enabled", json={"enabled": False})
        self.assertEqual(res_off.status_code, 200)
        self.assertFalse(res_off.get_json()["enabled"])

    def test_lovelace_yaml_generator_stock_cards_only_and_parses_cleanly(self):
        allowed_types = {
            "sections", "grid", "heading", "gauge", "markdown", "tile",
            "history-graph", "statistics-graph", "entity", "numeric-input",
        }

        def _collect_types(obj, out: set[str]):
            if isinstance(obj, dict):
                if "type" in obj and isinstance(obj["type"], str):
                    out.add(obj["type"])
                for v in obj.values():
                    _collect_types(v, out)
            elif isinstance(obj, list):
                for item in obj:
                    _collect_types(item, out)

        for unit, inc_cal in (("F", "1"), ("C", "0")):
            res = self.test_client.get(
                f"/api/battery_health/{self.bat_sn}/lovelace_yaml?temp_unit={unit}&include_calibration={inc_cal}"
            )
            self.assertEqual(res.status_code, 200)
            payload = res.get_json()
            self.assertEqual(payload["temp_unit"], unit)
            doc = yaml.safe_load(payload["yaml"])
            self.assertEqual(doc["type"], "sections")
            self.assertEqual(doc["path"], "battery-health")
            types_used: set[str] = set()
            _collect_types(doc, types_used)
            self.assertFalse(any(t.startswith("custom:") for t in types_used), f"Unexpected custom card: {types_used}")
            self.assertTrue(types_used.issubset(allowed_types), f"Unexpected card types: {types_used - allowed_types}")
            if inc_cal == "1":
                self.assertIn("start_health_check", payload["yaml"])
            else:
                self.assertNotIn("start_health_check", payload["yaml"])
            self.assertIn(f"battery_{self.bat_sn.lower()}_health_cell_voltage_skew", payload["yaml"])

        res_404 = self.test_client.get("/api/battery_health/DOESNOTEXIST/lovelace_yaml")
        self.assertEqual(res_404.status_code, 404)


if __name__ == "__main__":
    unittest.main()
