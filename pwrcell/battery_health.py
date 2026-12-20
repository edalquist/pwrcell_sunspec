"""Derived Battery Health, Module Diagnostics & Runtime Calculator.

Computes pack-level and per-module health metrics (cell voltage skew, module voltage/temperature
spreads, effective capacity, DC round-trip efficiency, equivalent cycles, target SoC, and ETA)
directly inside the add-on so Home Assistant users need zero manual template sensors.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .catalog import HomeAssistantHint
from .state import FieldSource, StateField, StateStore, UnifiedDevice

logger = logging.getLogger(__name__)

# Derived field key -> required SunSpec polling paths
DERIVED_DEPENDENCY_PATHS: Dict[str, Tuple[str, ...]] = {
    "battery.health.cell_voltage_skew": ("battery.lithium_ion_string",),
    "battery.health.module_voltage_spread": ("battery.DCB105_warranty",),
    "battery.health.module_temperature_spread": ("battery.lithium_ion_string",),
    "battery.health.effective_energy_capacity": ("battery.battery",),
    "battery.health.dc_round_trip_efficiency": ("battery.battery",),
    "battery.health.equivalent_cycles": ("battery.battery",),
    "battery.health.target_soc": ("battery.battery",),
    "battery.health.estimated_runtime": ("battery.battery",),
    "battery.health.estimated_target_time": ("battery.battery",),
    "battery.health.module.": ("battery.lithium_ion_string",),
}

_MOD_804_RE = re.compile(r"^battery\.lithium_ion_string\.lithium_ion_string_module\.(\d+)\.(.+)$")
_MOD_64252_RE = re.compile(r"^battery\.DCB105_warranty\.DCB105_module\.(\d+)\.(.+)$")

_ISLANDED_STATES = frozenset({
    "ISLANDED",
    "ISLANDED_WITH_ACCPV",
    "ISLANDED_WITHOUT_ACCPV",
    "ISLAND_OVERLOAD",
})

_CHARGING_BATTERY_STATES = frozenset({
    "CHARGING_BATTERY",
    "BULK_CHARGING_BATTERY",
    "ABSORPTION_CHARGING_BATTERY",
    "FLOAT_CHARGING_BATTERY",
    "EQUALIZE_CHARGING_BATTERY",
})

_INVERTER_RELEVANT_FIELDS = frozenset({
    "system_mode",
    "SysMd",
    "inverter_state_name",
    "inverter_state",
    "St",
    "InvSt",
    "inverter_max_power_w",
})


def expand_derived_dependency_paths(paths: Iterable[str]) -> List[str]:
    """Expand any ``battery.health.*`` derived paths to include their backing SunSpec paths."""
    expanded: List[str] = []
    seen: set[str] = set()
    for raw_p in paths:
        if not raw_p or not isinstance(raw_p, str):
            continue
        p = raw_p.strip()
        if not p:
            continue
        if p not in seen:
            expanded.append(p)
            seen.add(p)

        clean = p.split(":", 1)[1].strip() if ":" in p else p
        if clean.startswith("battery.health."):
            deps: List[str] = []
            if clean in DERIVED_DEPENDENCY_PATHS:
                deps.extend(DERIVED_DEPENDENCY_PATHS[clean])
            elif clean.startswith("battery.health.module."):
                deps.extend(DERIVED_DEPENDENCY_PATHS["battery.health.module."])
            else:
                deps.extend((
                    "battery.battery",
                    "battery.lithium_ion_string",
                    "battery.DCB105_warranty",
                ))
            for d in deps:
                if d not in seen:
                    expanded.append(d)
                    seen.add(d)
    return expanded


def _as_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(val, str):
        try:
            f = float(val.strip())
            return None if (math.isnan(f) or math.isinf(f)) else f
        except ValueError:
            return None
    return None


def _as_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


class BatteryHealthCalculator:
    """Computes derived battery health, module skew, and runtime StateFields."""

    def __init__(
        self,
        state_store: StateStore,
        calibration_state_provider: Optional[Callable[[str], str]] = None,
        clock: Optional[Callable[[], float]] = None,
        min_recompute_interval: float = 0.0,
    ):
        self.state_store = state_store
        self._calibration_state_provider = calibration_state_provider
        self._clock = clock or time.time
        self._min_recompute_interval = float(min_recompute_interval)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._last_recompute: Dict[str, float] = {}
        self._attached = False

    def set_calibration_state_provider(self, provider: Callable[[str], str]) -> None:
        self._calibration_state_provider = provider

    def attach(self) -> None:
        """Subscribe to StateStore updates and run initial computation."""
        with self._lock:
            if self._attached:
                return
            self._attached = True
        self.state_store.subscribe(self._on_field_update)
        self.recompute_all()

    def _on_field_update(self, field: StateField) -> None:
        # Ignore our own computed fields to avoid infinite recursion.
        if field.source == FieldSource.COMPUTED:
            return
        if (field.key or "").startswith("battery.health."):
            return
        if getattr(self._local, "busy", False):
            return

        dev_type = (field.key.split(".", 1)[0] if field.key and "." in field.key else "").lower()
        if dev_type == "battery" and field.device_sn:
            self.recompute_device(field.device_sn)
        elif dev_type in ("inverter", "rebus_beacon"):
            # Mode or islanded state changes affect target SoC & ETA for all batteries
            if field.name not in _INVERTER_RELEVANT_FIELDS:
                return
            for bat in self.state_store.get_devices_by_type("battery"):
                self.recompute_device(bat.serial_number)

    def recompute_all(self) -> None:
        """Recompute derived health fields for every registered battery device."""
        for bat in self.state_store.get_devices_by_type("battery"):
            self.recompute_device(bat.serial_number, force=True)

    # ── Reading helpers ────────────────────────────────────────────────────

    def _field_val(self, dev: UnifiedDevice, *keys: str) -> Any:
        fields = dev.fields
        for k in keys:
            f = fields.get(k)
            if f is not None and f.value is not None:
                return f.value
        return None

    def _compound_or_field_val(self, dev: UnifiedDevice, concept_id: str, *fallback_keys: str) -> Any:
        try:
            cv = self.state_store.get_compound_view(concept_id, device_sn=dev.serial_number)
            if cv is not None and cv.latest_value is not None:
                return cv.latest_value
        except Exception:
            pass
        return self._field_val(dev, *fallback_keys)

    def _get_inverter_context(self) -> Tuple[Optional[str], Optional[str], Optional[float]]:
        """Return (system_mode, inverter_state, inverter_max_power_w)."""
        inv = self.state_store.get_inverter()
        beacon = self.state_store.get_beacon()

        sys_mode: Optional[str] = None
        inv_state: Optional[str] = None
        inv_max_w: Optional[float] = None

        if inv:
            sys_mode = _as_str(self._compound_or_field_val(
                inv, "system_mode", "inverter.live.system_mode", "inverter.inverter_status.SysMd",
            ))
            inv_state = _as_str(self._compound_or_field_val(
                inv, "inverter_state", "inverter.live.inverter_state_name", "inverter.REbus_status.St",
            ))
            inv_max_w = _as_float(self._field_val(inv, "inverter.live.inverter_max_power_w"))

        if not sys_mode and beacon:
            sys_mode = _as_str(self._compound_or_field_val(
                beacon, "beacon_system_mode", "rebus_beacon.REbus_dir.SysMd",
            ))

        if sys_mode:
            alias_map = {
                "GRID_CONNECT": "GRID_TIE",
                "FULL_EXPORT": "SELL",
                "ARBITRAGE": "REMOTE_ARBITRAGE",
            }
            sys_mode = alias_map.get(sys_mode.upper(), sys_mode.upper())
        if inv_state:
            inv_state = inv_state.upper()

        return sys_mode, inv_state, inv_max_w

    def _get_calibration_state(self, device_sn: str) -> str:
        if self._calibration_state_provider is None:
            return "IDLE"
        try:
            st = self._calibration_state_provider(device_sn)
            return str(st).upper() if st else "IDLE"
        except Exception:
            return "IDLE"

    # ── Core extraction & calculation ──────────────────────────────────────

    def _extract_modules(self, dev: UnifiedDevice) -> List[Dict[str, Any]]:
        """Discover and collect per-module metrics for indices 1..N."""
        by_idx: Dict[int, Dict[str, Any]] = {}
        fields_snapshot = list(dev.fields.items())

        for key, field in fields_snapshot:
            if field.value is None:
                continue
            m804 = _MOD_804_RE.match(key)
            if m804:
                idx = int(m804.group(1))
                pt = m804.group(2)
                entry = by_idx.setdefault(idx, {"index": idx})
                entry[f"m804_{pt}"] = _as_float(field.value)
                continue
            m64252 = _MOD_64252_RE.match(key)
            if m64252:
                idx = int(m64252.group(1))
                pt = m64252.group(2)
                entry = by_idx.setdefault(idx, {"index": idx})
                entry[f"m64252_{pt}"] = _as_float(field.value)

        modules: List[Dict[str, Any]] = []
        pack_vs: List[float] = []
        for idx in sorted(by_idx.keys()):
            e = by_idx[idx]
            soh = e.get("m804_ModSoH") if e.get("m804_ModSoH") is not None else e.get("m64252_SOH")
            soc = e.get("m804_ModSoC") if e.get("m804_ModSoC") is not None else e.get("m64252_SOC")
            pack_v = e.get("m64252_PackV")
            cv_avg = e.get("m804_ModCellVAvg")
            cv_max = e.get("m804_ModCellVMax") if e.get("m804_ModCellVMax") is not None else e.get("m64252_MaxCellV")
            cv_min = e.get("m804_ModCellVMin") if e.get("m804_ModCellVMin") is not None else e.get("m64252_MinCellV")
            t_avg = e.get("m804_ModCellTmpAvg")
            t_max = e.get("m804_ModCellTmpMax")
            t_min = e.get("m804_ModCellTmpMin")

            cell_skew_mv = (
                int(round((cv_max - cv_min) * 1000.0))
                if cv_max is not None and cv_min is not None and cv_max >= cv_min
                else None
            )
            temp_delta_c = (
                round(t_max - t_min, 2)
                if t_max is not None and t_min is not None and t_max >= t_min
                else None
            )
            if pack_v is not None:
                pack_vs.append(pack_v)

            modules.append({
                "index": idx,
                "soh": round(soh, 1) if soh is not None else None,
                "soc": round(soc, 1) if soc is not None else None,
                "pack_v": round(pack_v, 2) if pack_v is not None else None,
                "delta_mean_mv": None,  # filled below
                "cell_v_avg": round(cv_avg, 3) if cv_avg is not None else None,
                "cell_v_min": round(cv_min, 3) if cv_min is not None else None,
                "cell_v_max": round(cv_max, 3) if cv_max is not None else None,
                "cell_skew_mv": cell_skew_mv,
                "temp_c_avg": round(t_avg, 2) if t_avg is not None else None,
                "temp_c_min": round(t_min, 2) if t_min is not None else None,
                "temp_c_max": round(t_max, 2) if t_max is not None else None,
                "temp_delta_c": temp_delta_c,
            })

        if pack_vs:
            mean_pv = sum(pack_vs) / len(pack_vs)
            for mod in modules:
                if mod["pack_v"] is not None:
                    mod["delta_mean_mv"] = int(round((mod["pack_v"] - mean_pv) * 1000.0))

        return modules

    def _compute_metrics(self, dev: UnifiedDevice) -> Dict[str, Any]:
        modules = self._extract_modules(dev)

        soc = _as_float(self._compound_or_field_val(
            dev, "battery_soc", "battery.live.state_of_charge", "battery.battery.SoC",
        ))
        soh = _as_float(self._compound_or_field_val(
            dev, "battery_soh", "battery.live.state_of_health", "battery.battery.SoH",
        ))
        pack_v = _as_float(self._compound_or_field_val(
            dev, "battery_voltage", "battery.REbus_status.V", "battery.battery.V",
        ))
        power_w = _as_float(self._compound_or_field_val(
            dev, "battery_power", "battery.live.battery_power_w", "battery.DCB105_warranty.W",
        ))
        rebus_v = _as_float(self._field_val(dev, "battery.REbus_status.V"))
        converter_temp_c = _as_float(self._compound_or_field_val(
            dev, "battery_temperature", "battery.REbus_status.T",
        ))
        batt_state = _as_str(self._field_val(dev, "battery.battery.State"))
        bank_state = _as_str(self._field_val(dev, "battery.REbus_status.St"))
        if batt_state:
            batt_state = batt_state.upper()
        if bank_state:
            bank_state = bank_state.upper()

        wh_rtg = _as_float(self._field_val(dev, "battery.battery.WHRtg"))
        charged_wh = _as_float(self._compound_or_field_val(
            dev, "battery_imported_energy", "battery.live.storage_charged_energy_wh",
        ))
        discharged_wh = _as_float(self._compound_or_field_val(
            dev, "battery_exported_energy", "battery.live.storage_discharged_energy_wh",
        ))

        max_cell_v = _as_float(self._compound_or_field_val(
            dev, "max_cell_voltage", "battery.lithium_ion_string.CellVMax",
        ))
        min_cell_v = _as_float(self._compound_or_field_val(
            dev, "min_cell_voltage", "battery.lithium_ion_string.CellVMin",
        ))
        if max_cell_v is None:
            m_maxes = [m["cell_v_max"] for m in modules if m["cell_v_max"] is not None]
            max_cell_v = max(m_maxes) if m_maxes else None
        if min_cell_v is None:
            m_mins = [m["cell_v_min"] for m in modules if m["cell_v_min"] is not None]
            min_cell_v = min(m_mins) if m_mins else None

        cell_voltage_skew_mv = (
            int(round((max_cell_v - min_cell_v) * 1000.0))
            if max_cell_v is not None and min_cell_v is not None and max_cell_v >= min_cell_v
            else None
        )

        pack_vs = [m["pack_v"] for m in modules if m["pack_v"] is not None]
        module_voltage_spread_v = (
            round(max(pack_vs) - min(pack_vs), 2) if len(pack_vs) >= 2 else None
        )

        mod_t_avgs = [m["temp_c_avg"] for m in modules if m["temp_c_avg"] is not None]
        mod_t_mins = [m["temp_c_min"] for m in modules if m["temp_c_min"] is not None]
        mod_t_maxs = [m["temp_c_max"] for m in modules if m["temp_c_max"] is not None]

        # String-level min/max/avg temperatures (fall back to module rollups)
        str_t_avg = _as_float(self._field_val(dev, "battery.lithium_ion_string.ModTmpAvg"))
        str_t_min = _as_float(self._field_val(dev, "battery.lithium_ion_string.ModTmpMin"))
        str_t_max = _as_float(self._field_val(dev, "battery.lithium_ion_string.ModTmpMax"))

        min_mod_temp_c = (
            str_t_min if str_t_min is not None
            else (min(mod_t_mins) if mod_t_mins else (min(mod_t_avgs) if mod_t_avgs else None))
        )
        max_mod_temp_c = (
            str_t_max if str_t_max is not None
            else (max(mod_t_maxs) if mod_t_maxs else (max(mod_t_avgs) if mod_t_avgs else None))
        )
        avg_mod_temp_c = (
            str_t_avg if str_t_avg is not None
            else (sum(mod_t_avgs) / len(mod_t_avgs) if mod_t_avgs else None)
        )

        module_temp_spread_c = (
            round(max(mod_t_avgs) - min(mod_t_avgs), 2) if len(mod_t_avgs) >= 2 else None
        )
        pack_temp_span_c = (
            round(max_mod_temp_c - min_mod_temp_c, 2)
            if max_mod_temp_c is not None and min_mod_temp_c is not None and max_mod_temp_c >= min_mod_temp_c
            else module_temp_spread_c
        )

        nameplate_kwh = round(wh_rtg / 1000.0, 2) if (wh_rtg is not None and wh_rtg > 0) else None
        effective_kwh = (
            round((wh_rtg / 1000.0) * (soh / 100.0), 2)
            if (wh_rtg is not None and wh_rtg > 0 and soh is not None)
            else None
        )
        dc_rte_pct = (
            round((discharged_wh / charged_wh) * 100.0, 1)
            if (discharged_wh is not None and charged_wh is not None and charged_wh > 0)
            else None
        )
        equiv_cycles = (
            round(discharged_wh / wh_rtg, 1)
            if (discharged_wh is not None and wh_rtg is not None and wh_rtg > 0)
            else None
        )

        # Target SoC & Runtime ETA
        rsv_min = _as_float(self._field_val(dev, "battery.battery.SoCRsvMin"))
        rsv_max = _as_float(self._field_val(dev, "battery.battery.SoCRsvMax"))
        soc_min = _as_float(self._field_val(dev, "battery.battery.SoCMin"))
        soc_max = _as_float(self._field_val(dev, "battery.battery.SoCMax"))
        i_chg_max = _as_float(self._field_val(dev, "battery.battery.AChaMax"))
        i_dis_max = _as_float(self._field_val(dev, "battery.battery.ADisChaMax"))
        p_dis_hw_max = _as_float(self._field_val(dev, "battery.live.max_discharge_power_w"))

        sys_mode, inv_state, inv_max_w = self._get_inverter_context()
        fsm_state = self._get_calibration_state(dev.serial_number)

        target_soc = self._compute_target_soc(
            soc=soc,
            power_w=power_w,
            rsv_min=15.0 if rsv_min is None else rsv_min,
            rsv_max=100.0 if rsv_max is None else rsv_max,
            soc_min=15.0 if soc_min is None else soc_min,
            soc_max=100.0 if soc_max is None else soc_max,
            i_chg_max=35.0 if i_chg_max is None else i_chg_max,
            sys_mode=sys_mode,
            inv_state=inv_state,
            batt_state=batt_state,
            fsm_state=fsm_state,
        )

        est_runtime_h, est_target_iso = self._compute_runtime_and_eta(
            soc=soc,
            target_soc=target_soc,
            power_w=power_w,
            effective_kwh=effective_kwh,
            nameplate_kwh=nameplate_kwh,
            pack_v=pack_v,
            i_chg_max=35.0 if i_chg_max is None else i_chg_max,
            i_dis_max=35.0 if i_dis_max is None else i_dis_max,
            p_dis_hw_max=10000.0 if p_dis_hw_max is None else p_dis_hw_max,
            inv_max_w=10000.0 if inv_max_w is None else inv_max_w,
        )

        # Pack health badge (thresholds in mV, °C, %)
        # 8°F ≈ 4.44°C, 15°F ≈ 8.33°C
        health_status = "unknown"
        if cell_voltage_skew_mv is not None or soh is not None:
            sk = cell_voltage_skew_mv if cell_voltage_skew_mv is not None else 0
            ts = pack_temp_span_c if pack_temp_span_c is not None else 0.0
            sh = soh if soh is not None else 100.0
            if sk < 25 and ts < 4.5 and sh >= 85.0:
                health_status = "healthy"
            elif sk < 50 and ts < 8.5 and sh >= 70.0:
                health_status = "watch"
            else:
                health_status = "attention"

        mod_sohs = [m["soh"] for m in modules if m["soh"] is not None]
        min_soh = min(mod_sohs) if mod_sohs else None
        max_soh = max(mod_sohs) if mod_sohs else None
        limiting_mod = (
            next((m["index"] for m in modules if m["soh"] == min_soh), None)
            if min_soh is not None
            else None
        )

        return {
            "device_sn": dev.serial_number,
            "module_count": len(modules),
            "modules": modules,
            "health_status": health_status,
            "soc": round(soc, 1) if soc is not None else None,
            "soh": round(soh, 1) if soh is not None else None,
            "min_module_soh": min_soh,
            "max_module_soh": max_soh,
            "limiting_module_index": limiting_mod,
            "pack_voltage_v": round(pack_v, 1) if pack_v is not None else None,
            "rebus_voltage_v": round(rebus_v, 1) if rebus_v is not None else None,
            "power_w": round(power_w, 1) if power_w is not None else None,
            "converter_temp_c": round(converter_temp_c, 2) if converter_temp_c is not None else None,
            "battery_state": batt_state,
            "bank_state": bank_state,
            "inverter_state": inv_state,
            "system_mode": sys_mode,
            "max_cell_v": round(max_cell_v, 3) if max_cell_v is not None else None,
            "min_cell_v": round(min_cell_v, 3) if min_cell_v is not None else None,
            "cell_voltage_skew_mv": cell_voltage_skew_mv,
            "module_voltage_spread_v": module_voltage_spread_v,
            "avg_module_temp_c": round(avg_mod_temp_c, 2) if avg_mod_temp_c is not None else None,
            "min_module_temp_c": round(min_mod_temp_c, 2) if min_mod_temp_c is not None else None,
            "max_module_temp_c": round(max_mod_temp_c, 2) if max_mod_temp_c is not None else None,
            "module_temperature_spread_c": module_temp_spread_c,
            "pack_temp_span_c": pack_temp_span_c,
            "nameplate_energy_capacity_kwh": nameplate_kwh,
            "effective_energy_capacity_kwh": effective_kwh,
            "charged_energy_wh": round(charged_wh, 1) if charged_wh is not None else None,
            "discharged_energy_wh": round(discharged_wh, 1) if discharged_wh is not None else None,
            "dc_round_trip_efficiency_pct": dc_rte_pct,
            "equivalent_cycles": equiv_cycles,
            "target_soc_pct": target_soc,
            "estimated_runtime_h": est_runtime_h,
            "estimated_target_time": est_target_iso,
            "limits": {
                "soc_min": soc_min,
                "soc_max": soc_max,
                "rsv_min": rsv_min,
                "rsv_max": rsv_max,
                "max_charge_current_a": i_chg_max,
                "max_discharge_current_a": i_dis_max,
            },
        }

    @staticmethod
    def _compute_target_soc(
        *,
        soc: Optional[float],
        power_w: Optional[float],
        rsv_min: float,
        rsv_max: float,
        soc_min: float,
        soc_max: float,
        i_chg_max: float,
        sys_mode: Optional[str],
        inv_state: Optional[str],
        batt_state: Optional[str],
        fsm_state: str,
    ) -> Optional[float]:
        if soc is None or sys_mode is None:
            return None
        p_w = 0.0 if power_w is None else power_w
        islanded = bool(inv_state and inv_state in _ISLANDED_STATES)
        chg_ceil_rsv = min(rsv_max, soc_max)
        if fsm_state in ("RECHARGING", "TOP_BALANCING") or sys_mode == "PRIORITY_BACKUP" or soc > chg_ceil_rsv:
            chg_target = soc_max
        elif sys_mode == "GRID_TIE" and soc < rsv_min:
            chg_target = min(rsv_min, soc_max)
        else:
            chg_target = chg_ceil_rsv

        grid_floor = max(rsv_min, soc_min)
        raw_dis_target = soc_min if islanded else grid_floor
        if soc > raw_dis_target:
            dis_target = raw_dis_target
        elif soc > soc_min:
            dis_target = soc_min
        else:
            dis_target = 2.0

        is_charging = p_w < -25.0 or (batt_state in _CHARGING_BATTERY_STATES and p_w < -10.0)
        is_discharging = p_w > 25.0 or (batt_state == "DISCHARGING_BATTERY" and p_w > 10.0)

        if is_charging:
            return round(chg_target, 1)
        if is_discharging:
            return round(dis_target, 1)
        if fsm_state in ("DISCHARGING", "RESTING"):
            return round(grid_floor, 1)
        if fsm_state in ("RECHARGING", "TOP_BALANCING") or sys_mode == "PRIORITY_BACKUP":
            return round(soc_max, 1)
        if islanded or sys_mode == "SELL":
            return round(raw_dis_target, 1)
        if sys_mode == "CLEAN_BACKUP":
            return round(chg_ceil_rsv, 1)
        if i_chg_max <= 0:
            return round(raw_dis_target, 1)
        if soc < rsv_min:
            return round(chg_ceil_rsv, 1)
        return round(raw_dis_target, 1)

    def _compute_runtime_and_eta(
        self,
        *,
        soc: Optional[float],
        target_soc: Optional[float],
        power_w: Optional[float],
        effective_kwh: Optional[float],
        nameplate_kwh: Optional[float],
        pack_v: Optional[float],
        i_chg_max: float,
        i_dis_max: float,
        p_dis_hw_max: float,
        inv_max_w: float,
    ) -> Tuple[Optional[float], Optional[str]]:
        if soc is None or target_soc is None or power_w is None:
            return None, None
        eff_kwh = effective_kwh if (effective_kwh is not None and effective_kwh > 0) else nameplate_kwh
        if eff_kwh is None or eff_kwh <= 0:
            return None, None

        v_dc = pack_v if (pack_v is not None and pack_v > 100.0) else 288.0
        chg_cap_w = min(i_chg_max * v_dc, inv_max_w)
        dis_cap_w = min(i_dis_max * v_dc, p_dis_hw_max, inv_max_w)

        runtime_h: Optional[float] = None
        if power_w < -25.0 and i_chg_max > 0 and target_soc > soc:
            rate_w = min(-power_w, chg_cap_w * 1.05)
            rem_kwh = eff_kwh * (target_soc - soc) / 100.0
            if rate_w > 25.0:
                runtime_h = round(rem_kwh / (rate_w / 1000.0), 2)
        elif power_w > 25.0 and i_dis_max > 0 and soc > target_soc:
            rate_w = min(power_w, dis_cap_w * 1.05)
            rem_kwh = eff_kwh * (soc - target_soc) / 100.0
            if rate_w > 25.0:
                runtime_h = round(rem_kwh / (rate_w / 1000.0), 2)

        if runtime_h is None or runtime_h <= 0:
            return None, None

        eta_dt = datetime.fromtimestamp(self._clock(), tz=timezone.utc) + timedelta(hours=runtime_h)
        eta_dt = eta_dt.replace(second=0, microsecond=0)
        return runtime_h, eta_dt.isoformat()

    # ── Public API ─────────────────────────────────────────────────────────

    def get_battery_health_snapshot(self, device_sn: str) -> Optional[Dict[str, Any]]:
        """Return structured pack & module diagnostics for a battery cabinet."""
        dev = self.state_store.get_device(device_sn)
        if not dev or dev.device_type != "battery":
            return None
        return self._compute_metrics(dev)

    def recompute_device(self, device_sn: str, force: bool = False) -> None:
        """Recompute and write derived ``battery.health.*`` fields onto StateStore."""
        dev = self.state_store.get_device(device_sn)
        if not dev or dev.device_type != "battery":
            return

        now = self._clock()
        with self._lock:
            last = self._last_recompute.get(device_sn, 0.0)
            if not force and self._min_recompute_interval > 0 and (now - last) < self._min_recompute_interval:
                return
            self._last_recompute[device_sn] = now

        if getattr(self._local, "busy", False):
            return
        self._local.busy = True
        try:
            m = self._compute_metrics(dev)
            sn = dev.serial_number

            def _set(
                name: str,
                label: str,
                description: str,
                value: Any,
                units: Optional[str] = None,
                device_class: Optional[str] = None,
                state_class: Optional[str] = None,
                precision: Optional[int] = None,
                entity_category: Optional[str] = "diagnostic",
                group_name: Optional[str] = None,
                group_index: Optional[int] = None,
                group_path: Optional[str] = None,
                group_label: Optional[str] = None,
            ) -> None:
                target_key = (
                    f"battery.health.{group_path.strip('.')}.{name}"
                    if group_path
                    else f"battery.health.{name}"
                )
                existing = dev.fields.get(target_key)
                if existing is not None and existing.value == value:
                    return
                hint = HomeAssistantHint(
                    platform="sensor",
                    device_class=device_class,
                    state_class=state_class,
                    unit_of_measurement=units,
                    entity_category=entity_category,
                    suggested_display_precision=precision,
                )
                self.state_store.set_field(
                    device_sn=sn,
                    name=name,
                    label=label,
                    description=description,
                    value=value,
                    raw_value=value,
                    units=units,
                    source=FieldSource.COMPUTED,
                    access="R",
                    ha_hint=hint,
                    sub_group="health",
                    model_name="health",
                    model_label="Battery Health (Derived)",
                    group_name=group_name,
                    group_index=group_index,
                    group_path=group_path,
                    group_label=group_label,
                )

            _set(
                "cell_voltage_skew",
                "Cell Voltage Skew",
                "Difference between highest and lowest cell voltage across the battery pack",
                m["cell_voltage_skew_mv"],
                units="mV",
                device_class="voltage",
                state_class="measurement",
                precision=0,
            )
            _set(
                "module_voltage_spread",
                "Module Voltage Spread",
                "Difference between highest and lowest module pack voltage",
                m["module_voltage_spread_v"],
                units="V",
                device_class="voltage",
                state_class="measurement",
                precision=2,
            )
            _set(
                "module_temperature_spread",
                "Module Temperature Spread",
                "Temperature difference between warmest and coolest battery module",
                m["module_temperature_spread_c"],
                units="°C",
                device_class="temperature_delta",
                state_class="measurement",
                precision=1,
            )
            _set(
                "effective_energy_capacity",
                "Effective Energy Capacity",
                "Estimated usable energy capacity (nameplate capacity scaled by State of Health)",
                m["effective_energy_capacity_kwh"],
                units="kWh",
                device_class="energy_storage",
                state_class="measurement",
                precision=2,
            )
            _set(
                "dc_round_trip_efficiency",
                "DC Round-Trip Efficiency",
                "Cumulative lifetime ratio of discharged energy to charged energy",
                m["dc_round_trip_efficiency_pct"],
                units="%",
                device_class=None,
                state_class="measurement",
                precision=1,
            )
            _set(
                "equivalent_cycles",
                "Equivalent Full Cycles",
                "Lifetime discharged energy divided by nameplate energy capacity",
                m["equivalent_cycles"],
                units="cycles",
                device_class=None,
                state_class="total_increasing",
                precision=1,
            )
            _set(
                "target_soc",
                "Target SoC",
                "Active charge or discharge SoC target based on mode, reserves, and calibration state",
                m["target_soc_pct"],
                units="%",
                device_class="battery",
                state_class="measurement",
                precision=1,
                entity_category=None,
            )
            _set(
                "estimated_runtime",
                "Estimated Time to Target",
                "Estimated hours to reach the active target SoC at current battery power",
                m["estimated_runtime_h"],
                units="h",
                device_class="duration",
                state_class="measurement",
                precision=2,
                entity_category=None,
            )
            _set(
                "estimated_target_time",
                "Estimated Target Time",
                "Estimated timestamp when the battery will reach its active target SoC",
                m["estimated_target_time"],
                units=None,
                device_class="timestamp",
                state_class=None,
                precision=None,
                entity_category=None,
            )

            for mod in m["modules"]:
                idx = mod["index"]
                _set(
                    "cell_voltage_skew",
                    f"Module {idx} Cell Voltage Skew",
                    f"Difference between highest and lowest cell voltage in battery module {idx}",
                    mod["cell_skew_mv"],
                    units="mV",
                    device_class="voltage",
                    state_class="measurement",
                    precision=0,
                    group_name="module",
                    group_index=idx,
                    group_path=f"module.{idx}",
                    group_label=f"Module {idx}",
                )
        finally:
            self._local.busy = False
