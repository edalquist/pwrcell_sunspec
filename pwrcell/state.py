"""Unified Device State Store for Generac PWRcell.

Maintains a single coherent in-memory state tree merging real-time push telemetry
from internal MQTT with SunSpec Modbus registers, providing field-level metadata,
Home Assistant hints, and change subscription hooks.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .catalog import (
    HomeAssistantHint,
    ModelCatalog,
    SUNSPEC_SENTINELS_BY_TYPE,
    SunspecPointDef,
    VENDOR_PSEUDO_SENTINELS_BY_TYPE,
    format_group_field_label,
    format_group_label,
    get_catalog,
    get_suggested_precision,
    infer_ha_classes,
    is_scale_factor_point,
    is_sunspec_sentinel,
    is_vendor_pseudo_sentinel,
    should_ingest_model_groups,
    strip_group_indices,
)
from .mapping import MappingRegistry, apply_transform
from .mqtt import LiveTelemetrySnapshot

logger = logging.getLogger(__name__)


# Plausibility bounds by measurement kind: (label, min, max, symmetric_abs_only)
_BOUNDS_BY_KIND = {
    "voltage": ("voltage", -10.0, 2000.0),      # PV/battery systems operate up to 1500V DC
    "frequency": ("frequency", 0.0, 100.0),     # 60Hz nominal, allowing generator ramps
    "percent": ("percentage", 0.0, 110.0),      # SoC/SoH with small float headroom
    "temperature": ("temperature", -60.0, 250.0),
    "power": ("power", -1000000.0, 1000000.0),  # up to 1 MW
    "power_kw": ("power", -1000.0, 1000.0),
    "current": ("current", -1000.0, 1000.0),    # whole-home CT services up to 1,000A
}
# Device-type-specific plausibility overrides keyed by (device_type, kind).
# Generac PV Link optimizers (S2501/S2502) are rated for 2,500 W continuous output;
# their firmware can emit transient 30,510 W (0x772E) glitches on Model 64207
# REbus_status.P at night while cycling between LOW_SUN and CONNECTING_INPUT.
_DEVICE_BOUNDS_OVERRIDES: Dict[Tuple[str, str], Tuple[str, float, float]] = {
    ("pv_link", "power"): ("power", -1000.0, 10000.0),
    ("pv_link", "power_kw"): ("power", -1.0, 10.0),
}
_KIND_BY_UNIT = {
    "V": "voltage", "HZ": "frequency", "%": "percent",
    "°C": "temperature", "C": "temperature", "DEG C": "temperature", "DEGC": "temperature",
    "W": "power", "KW": "power_kw", "A": "current",
}
_KIND_BY_DEVICE_CLASS = {
    "voltage": "voltage", "frequency": "frequency", "battery": "percent",
    "temperature": "temperature", "power": "power", "current": "current",
}


def _check_field_bounds(
    value: Any,
    units: Optional[str] = None,
    device_class: Optional[str] = None,
    name: Optional[str] = None,
    device_type: Optional[str] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    """Check a parsed/scaled field value against physical plausibility bounds.

    Returns ``(validated_value, rejected_label)`` where ``rejected_label`` is ``None`` when
    accepted, ``"overflow"`` for NaN/Inf/astronomical values, or the kind label (e.g. ``"voltage"``)
    when out of range.
    """
    if value is None:
        return None, None

    if is_scale_factor_point(name) or (name or "").lower().endswith("_sf") or (name or "").lower().startswith("sf_"):
        return value, None

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isnan(value) or math.isinf(value):
            return None, "overflow"

        # Check astronomical scale/overflow
        if abs(value) > 1e12:
            return None, "overflow"

        kind = _KIND_BY_UNIT.get((units or "").strip().upper())
        if kind is None:
            kind = _KIND_BY_DEVICE_CLASS.get((device_class or "").strip().lower())
        if kind is not None:
            dev_type_norm = (device_type or "").strip().lower()
            label, lo, hi = _DEVICE_BOUNDS_OVERRIDES.get(
                (dev_type_norm, kind), _BOUNDS_BY_KIND[kind]
            )
            if value < lo or value > hi:
                return None, label

    return value, None


def validate_field_value(
    value: Any,
    units: Optional[str] = None,
    device_class: Optional[str] = None,
    name: Optional[str] = None,
    *,
    log_warning: bool = True,
    device_type: Optional[str] = None,
) -> Optional[Any]:
    """Validate a parsed/scaled field value against physical plausibility bounds.

    Bounds are selected from the explicit units (authoritative) or device_class metadata, never from
    point-name substrings. Returns None if the value is invalid or physically implausible.
    """
    validated, rejected_label = _check_field_bounds(
        value,
        units=units,
        device_class=device_class,
        name=name,
        device_type=device_type,
    )
    if rejected_label and rejected_label != "overflow" and log_warning:
        logger.warning("Rejected out-of-bounds %s reading %s for %s (%s)", rejected_label, value, name, units)
    return validated


class FieldSource(str, Enum):
    MQTT_PUSH = "MQTT_PUSH"
    MODBUS_POLL = "MODBUS_POLL"
    MODBUS_CONFIG = "MODBUS_CONFIG"
    COMPUTED = "COMPUTED"


def get_active_modbus_to_mqtt_mapping() -> Dict[str, str]:
    """Dynamically return modbus to mqtt mapping from MappingRegistry."""
    return MappingRegistry.get_instance().get_modbus_to_mqtt_map()


def get_active_raw_to_compound_mapping() -> Dict[str, str]:
    """Dynamically return raw field key to compound field key mapping from MappingRegistry."""
    return MappingRegistry.get_instance().get_raw_to_compound_map()


# ── Declarative MQTT push telemetry → StateStore field tables ────────────────
_TELEMETRY_CONDITIONS = {
    "always": lambda v: True,
    "notnone": lambda v: v is not None,
    "gt0": lambda v: v is not None and v > 0,
    "truthy": lambda v: bool(v),
}


def _r1(v):
    return round(v, 1)


def _ws_to_wh(v):
    return round(v / 3600.0, 1)


def _same(v):
    return v


# Name-valued attrs whose raw_value is the numeric code
_SNAPSHOT_RAW_ATTR = {"system_mode_name": "system_mode", "inverter_state_name": "inverter_state"}


def _load_mqtt_telemetry_specs():
    """Load declarative telemetry ingestion specs from YAML configuration."""
    from pathlib import Path
    try:
        import yaml
    except ImportError:
        yaml = None

    if yaml is None:
        return [], []

    yaml_path = Path(__file__).resolve().parent / "data" / "mqtt_telemetry.yaml"
    if not yaml_path.exists():
        return [], []
    with open(yaml_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    convs = {
        "round1": _r1,
        "ws_to_wh": _ws_to_wh,
        "same": _same,
    }

    snapshots = []
    for s in data.get("snapshot_fields", []):
        hint = HomeAssistantHint(
            platform=s.get("platform", "sensor"),
            device_class=s.get("device_class"),
            state_class=s.get("state_class"),
            unit_of_measurement=s.get("units"),
            entity_category=s.get("entity_category"),
            options=s.get("options"),
        )
        snapshots.append((
            s["device"], s["name"], s["label"], s["description"],
            s["attr"], s["units"], hint, s.get("condition", "always"),
            convs.get(s.get("converter", "same"), _same)
        ))

    channels = []
    for c in data.get("channel_fields", []):
        type_names = tuple(c.get("channel_types", []))
        type_id = c.get("channel_type_id", 0)
        specs = []
        for s in c.get("fields", []):
            hint = HomeAssistantHint(
                platform=s.get("platform", "sensor"),
                device_class=s.get("device_class"),
                state_class=s.get("state_class"),
                unit_of_measurement=s.get("units"),
                entity_category=s.get("entity_category"),
                options=s.get("options"),
            )
            specs.append((
                s["device"], s["name"], s["label"], s["description"],
                s["attr"], s["units"], hint, s.get("condition", "always"),
                convs.get(s.get("converter", "same"), _same)
            ))
        channels.append((type_names, type_id, specs))

    return snapshots, channels


_SNAPSHOT_FIELD_SPECS, _CHANNEL_FIELD_SPECS = _load_mqtt_telemetry_specs()

_MQTT_DEV_KEY_TO_TYPE = {
    "inv": "inverter",
    "inverter": "inverter",
    "bat": "battery",
    "battery": "battery",
    "beacon": "rebus_beacon",
    "rebus_beacon": "rebus_beacon",
}


def _build_mqtt_live_spec_index() -> Dict[Tuple[str, str], Tuple[str, str, Optional[str], HomeAssistantHint]]:
    index: Dict[Tuple[str, str], Tuple[str, str, Optional[str], HomeAssistantHint]] = {}
    for s_dev, s_name, s_label, s_desc, _s_attr, s_units, s_hint, _cond, _conv in _SNAPSHOT_FIELD_SPECS:
        d_type = _MQTT_DEV_KEY_TO_TYPE.get(s_dev, s_dev)
        index[(d_type, s_name)] = (s_label, s_desc, s_units, s_hint)
    for _names, _ch_type, specs in _CHANNEL_FIELD_SPECS:
        for s_dev, s_name, s_label, s_desc, _s_attr, s_units, s_hint, _cond, _conv in specs:
            d_type = _MQTT_DEV_KEY_TO_TYPE.get(s_dev, s_dev)
            index.setdefault((d_type, s_name), (s_label, s_desc, s_units, s_hint))
    return index


_MQTT_LIVE_SPECS = _build_mqtt_live_spec_index()



from .concept import (
    ConceptSource,
    ConceptView,
    CompoundFieldView,
    UnifiedSource,
    UnifiedFieldGroup,
)



@dataclass
class StateField:
    """A single observable metric or configuration point on a device."""
    key: str  # e.g., 'inverter.live.solar_power_w' or 'inverter.inverter_status.SysMd'
    device_sn: str
    device_type: str  # 'inverter', 'battery', 'pv_link', 'rebus_beacon', 'icm'
    name: str  # e.g., 'solar_power_w' or 'SysMd'
    label: str  # Human readable label
    description: str
    value: Any  # Scaled/processed current value
    raw_value: Any
    units: Optional[str] = None
    point_type: Optional[str] = None  # e.g., 'enum16', 'uint16', 'int16', etc.
    is_enum: bool = False
    is_bitfield: bool = False
    bitmask_flags: Optional[List[str]] = None
    substate: Optional[int] = None
    source: FieldSource = FieldSource.MODBUS_POLL
    access: str = "R"  # "R" or "RW"
    symbols: Optional[List[Any]] = None  # Enum/bitfield symbol defs or names
    is_scale_factor: bool = False
    scale_factor_point: Optional[str] = None
    offset: Optional[int] = None
    size: int = 1
    mqtt_equivalent: Optional[str] = None
    compound_key: Optional[str] = None
    is_compound_raw: bool = False
    ha_hint: Optional[HomeAssistantHint] = None
    model_id: Optional[int] = None
    model_name: Optional[str] = None
    model_label: Optional[str] = None
    group_name: Optional[str] = None
    group_index: Optional[int] = None
    group_path: Optional[str] = None
    group_label: Optional[str] = None
    last_updated: float = field(default_factory=time.time)

    @property
    def is_compound(self) -> bool:
        """Raw fields are never compound views (CompoundFieldView.is_compound is True)."""
        return False

    @property
    def is_mutation_blocked(self) -> bool:
        """Return True if mutation of this field is blocked by safety configuration."""
        from .safety import is_mutation_blocked
        return is_mutation_blocked(self, device_sn=self.device_sn)

    @property
    def is_writable(self) -> bool:
        return self.access == "RW" and not self.is_mutation_blocked

    @property
    def active_flags(self) -> List[str]:
        """List of active flag names if this field is a bitfield."""
        if self.bitmask_flags is not None:
            return self.bitmask_flags
        if self.is_bitfield and isinstance(self.value, list):
            return self.value
        return []

    def is_flag_set(self, flag_name: str) -> bool:
        """Check whether a specific flag is active in this bitfield."""
        if not self.is_bitfield:
            return False
        clean = flag_name.strip().upper()
        for f in self.active_flags:
            if f.upper() == clean:
                return True
        if isinstance(self.raw_value, int) and self.symbols:
            for s in self.symbols:
                s_name = s.get("name") if isinstance(s, dict) else getattr(s, "name", None)
                s_val = s.get("value") if isinstance(s, dict) else getattr(s, "value", None)
                if s_name and s_name.upper() == clean and s_val is not None:
                    return bool(self.raw_value & (1 << int(s_val)))
        return False

    @property
    def flags_dict(self) -> Optional[Dict[str, bool]]:
        """Dictionary of {flag_name: bool} showing status of all known symbols for this bitfield."""
        if not self.is_bitfield or not self.symbols:
            return None
        active_set = {f.upper() for f in self.active_flags}
        res: Dict[str, bool] = {}
        for s in self.symbols:
            s_name = s.get("name") if isinstance(s, dict) else getattr(s, "name", None)
            s_val = s.get("value") if isinstance(s, dict) else getattr(s, "value", None)
            if s_name:
                is_active = (s_name.upper() in active_set)
                if not is_active and isinstance(self.raw_value, int) and s_val is not None:
                    is_active = bool(self.raw_value & (1 << int(s_val)))
                res[s_name] = is_active
        return res

    def _apply_custom_bounds(self, res: Dict[str, Any], sf_value: Optional[int] = None) -> Dict[str, Any]:
        """Apply custom user bounds overrides to computed field bounds."""
        try:
            from .bounds import get_custom_bounds
            c_bounds = get_custom_bounds(self.key, device_sn=self.device_sn, point_name=self.name)
            if c_bounds:
                c_min = c_bounds.get("min_value")
                c_max = c_bounds.get("max_value")
                c_step = c_bounds.get("step")

                mult = 10.0 ** sf_value if (sf_value is not None and -10 <= sf_value <= 10) else None

                if c_min is not None:
                    res["min_value"] = c_min
                    res["scaled_min"] = c_min
                    res["raw_min"] = int(round(c_min / mult)) if mult else int(c_min)

                if c_max is not None:
                    res["max_value"] = c_max
                    res["scaled_max"] = c_max
                    res["raw_max"] = int(round(c_max / mult)) if mult else int(c_max)

                if c_step is not None:
                    res["step"] = c_step

                res["is_custom"] = True
                unit_str = f" {self.units}" if self.units else ""
                r_min = res.get("raw_min")
                r_max = res.get("raw_max")
                step_str = f", step: {res['step']}" if res.get("step") is not None else ""
                raw_str = f", raw: {r_min:,} to {r_max:,}" if (r_min is not None and r_max is not None) else ""
                res["description"] = f"{res.get('min_value')} to {res.get('max_value')}{unit_str} (custom bounds{raw_str}{step_str})"
        except Exception as e:
            logger.debug("Failed applying custom bounds to %s: %s", self.key, e)
        return res

    def get_bounds(self, sf_value: Optional[int] = None) -> Dict[str, Any]:
        """Calculate SunSpec bounds restrictions for this field."""
        raw_bounds = {
            "uint16": (0, 65535),
            "int16": (-32768, 32767),
            "uint32": (0, 4294967295),
            "int32": (-2147483648, 2147483647),
            "uint64": (0, 18446744073709551615),
            "int64": (-9223372036854775808, 9223372036854775807),
            "acc16": (0, 65535),
            "acc32": (0, 4294967295),
            "acc64": (0, 18446744073709551615),
            "count": (0, 65535),
            "sunssf": (-10, 10),
        }

        sentinels = {
            "uint16": 0xFFFF,
            "int16": -0x8000,
            "uint32": 0xFFFFFFFF,
            "int32": -0x80000000,
            "sunssf": -0x8000,
            "acc16": 0xFFFF,
            "acc32": 0xFFFFFFFF,
        }

        p_type = self.point_type or "uint16"

        # 1. Enums
        if self.is_enum or (self.symbols and not self.is_bitfield):
            symbols_list = []
            valid_vals = []
            valid_names = []
            if self.symbols:
                for s in self.symbols:
                    s_name = s.get("name") if isinstance(s, dict) else getattr(s, "name", str(s))
                    s_val = s.get("value") if isinstance(s, dict) else getattr(s, "value", None)
                    s_lbl = s.get("label") if isinstance(s, dict) else getattr(s, "label", s_name)
                    if s_val is not None:
                        valid_vals.append(s_val)
                    if s_name:
                        valid_names.append(s_name)
                    symbols_list.append({"name": s_name, "value": s_val, "label": s_lbl})
            min_v = min(valid_vals) if valid_vals else 0
            max_v = max(valid_vals) if valid_vals else 65535
            desc = (
                f"{len(valid_names)} options: " + ", ".join(f"{s['name']}" + (f" ({s['value']})" if s['value'] is not None else "") for s in symbols_list)
                if symbols_list else f"Enum values: {min_v} to {max_v}"
            )
            return self._apply_custom_bounds({
                "category": "enum",
                "point_type": p_type,
                "raw_min": min_v,
                "raw_max": max_v,
                "min_value": min_v,
                "max_value": max_v,
                "step": 1,
                "units": self.units,
                "symbols": symbols_list,
                "valid_values": valid_vals,
                "valid_names": valid_names,
                "sentinel": None,
                "description": desc,
            }, sf_value=sf_value)

        # 2. Bitfields
        if self.is_bitfield:
            max_bits = self.size * 16
            max_mask = (1 << max_bits) - 1
            symbols_list = []
            if self.symbols:
                for s in self.symbols:
                    s_name = s.get("name") if isinstance(s, dict) else getattr(s, "name", str(s))
                    s_val = s.get("value") if isinstance(s, dict) else getattr(s, "value", 0)
                    s_lbl = s.get("label") if isinstance(s, dict) else getattr(s, "label", s_name)
                    symbols_list.append({"name": s_name, "value": s_val, "label": s_lbl})
            hex_mask = f"0x{max_mask:04X}" if max_bits == 16 else f"0x{max_mask:08X}"
            desc = f"Bitmask 0x0000 to {hex_mask} ({max_bits} bits, {len(symbols_list)} flags)"
            return self._apply_custom_bounds({
                "category": "bitfield",
                "point_type": p_type,
                "raw_min": 0,
                "raw_max": max_mask,
                "min_value": 0,
                "max_value": max_mask,
                "step": 1,
                "max_bits": max_bits,
                "mask_hex": hex_mask,
                "units": self.units,
                "symbols": symbols_list,
                "sentinel": None,
                "description": desc,
            }, sf_value=sf_value)

        # 3. Numeric types
        if p_type in raw_bounds:
            raw_min, raw_max = raw_bounds[p_type]
            scaled_min = None
            scaled_max = None
            step = 1
            if sf_value is not None and -10 <= sf_value <= 10:
                multiplier = 10.0 ** sf_value
                step = multiplier
                scaled_min = round(raw_min * multiplier, 6)
                scaled_max = round(raw_max * multiplier, 6)
                if step >= 1:
                    step = int(step)
                    scaled_min = int(scaled_min)
                    scaled_max = int(scaled_max)
                unit_str = f" {self.units}" if self.units else ""
                desc = f"{scaled_min} to {scaled_max}{unit_str} (raw: {raw_min:,} to {raw_max:,}, step: {step})"
            else:
                unit_str = f" {self.units}" if self.units else ""
                desc = f"{raw_min:,} to {raw_max:,}{unit_str}"

            calc_min = scaled_min if scaled_min is not None else raw_min
            calc_max = scaled_max if scaled_max is not None else raw_max

            from .catalog import normalize_ha_unit
            norm_u = normalize_ha_unit(self.units)
            pt_lower = self.name.lower()
            if norm_u == "%" or any(k in pt_lower for k in ("socmax", "socrsvmax", "socrsvmin", "socmin", "minrsvpct")):
                if calc_max is not None and calc_max > 100:
                    calc_max = 100 if isinstance(step, int) else 100.0
                if calc_min is not None and calc_min < 0:
                    calc_min = 0 if isinstance(step, int) else 0.0

            return self._apply_custom_bounds({
                "category": "numeric",
                "point_type": p_type,
                "raw_min": raw_min,
                "raw_max": raw_max,
                "scaled_min": scaled_min,
                "scaled_max": scaled_max,
                "min_value": calc_min,
                "max_value": calc_max,
                "step": step,
                "units": self.units,
                "sf": self.scale_factor_point,
                "sf_value": sf_value,
                "sentinel": sentinels.get(p_type),
                "description": desc,
            }, sf_value=sf_value)

        # 4. Floats
        if p_type in ("float32", "float64"):
            return self._apply_custom_bounds({
                "category": "float",
                "point_type": p_type,
                "raw_min": None,
                "raw_max": None,
                "min_value": None,
                "max_value": None,
                "step": "any",
                "units": self.units,
                "sf": None,
                "sf_value": None,
                "sentinel": None,
                "description": f"IEEE 754 {p_type} floating point" + (f" ({self.units})" if self.units else ""),
            }, sf_value=sf_value)

        # 5. Strings
        if p_type == "string":
            max_len = self.size * 2
            return self._apply_custom_bounds({
                "category": "string",
                "point_type": p_type,
                "max_length": max_len,
                "size_words": self.size,
                "units": None,
                "sf": None,
                "sf_value": None,
                "sentinel": None,
                "description": f"Max {max_len} characters ({self.size} registers)",
            }, sf_value=sf_value)

        return self._apply_custom_bounds({
            "category": "other",
            "point_type": p_type,
            "size_words": self.size,
            "units": self.units,
            "sf": self.scale_factor_point,
            "sf_value": None,
            "sentinel": None,
            "description": f"Type: {p_type}",
        }, sf_value=sf_value)

    def get_ha_category(self, category_overrides: Optional[Dict[str, str]] = None) -> Optional[str]:
        from .ha import get_effective_ha_category
        return get_effective_ha_category(self, self.device_sn, category_overrides=category_overrides)

    def to_dict(self, sf_value: Optional[int] = None, category_overrides: Optional[Dict[str, str]] = None) -> dict:
        serialized_symbols = None
        if self.symbols:
            serialized_symbols = []
            for s in self.symbols:
                if isinstance(s, dict):
                    serialized_symbols.append(s)
                elif hasattr(s, "to_dict"):
                    serialized_symbols.append(s.to_dict())
                elif hasattr(s, "name") and hasattr(s, "value"):
                    serialized_symbols.append({
                        "name": s.name,
                        "value": s.value,
                        "label": getattr(s, "label", None),
                        "desc": getattr(s, "desc", None),
                    })
                elif isinstance(s, str):
                    serialized_symbols.append({"name": s, "value": None, "label": s})

        raw_hex_str = None
        raw_bin_str = None
        if isinstance(self.raw_value, int) and -0x80000000 <= self.raw_value <= 0xFFFFFFFF:
            if self.size == 1:
                raw_hex_str = f"0x{self.raw_value & 0xFFFF:04X}"
                b = f"{self.raw_value & 0xFFFF:016b}"
                raw_bin_str = f"{b[0:4]} {b[4:8]} {b[8:12]} {b[12:16]}"
            elif self.size == 2:
                raw_hex_str = f"0x{self.raw_value & 0xFFFFFFFF:08X}"
                b = f"{self.raw_value & 0xFFFFFFFF:032b}"
                raw_bin_str = f"{b[0:4]} {b[4:8]} {b[8:12]} {b[12:16]} {b[16:20]} {b[20:24]} {b[24:28]} {b[28:32]}"
            else:
                raw_hex_str = f"0x{self.raw_value:X}"

        from .ha import get_effective_ha_platform
        ha_platform = get_effective_ha_platform(self)
        ha_device_class = self.ha_hint.device_class if self.ha_hint else None
        ha_precision = None
        if ha_platform == "sensor" and not self.is_enum and not self.is_bitfield and self.point_type != "string":
            eff_dclass = ha_device_class
            if eff_dclass != "enum":
                eff_unit = (self.ha_hint.unit_of_measurement if self.ha_hint else None) or self.units
                derived_prec = get_suggested_precision(
                    eff_unit,
                    device_class=eff_dclass,
                    point_name=self.name,
                    sf_value=sf_value,
                    sf_name=self.scale_factor_point,
                )
                hint_prec = self.ha_hint.suggested_display_precision if self.ha_hint else None
                if sf_value is not None:
                    ha_precision = derived_prec
                else:
                    cands = [p for p in (hint_prec, derived_prec) if p is not None]
                    ha_precision = max(cands) if cands else None

        ha_category = self.get_ha_category(category_overrides=category_overrides)
        ha_options = (
            self.ha_hint.options
            if (self.ha_hint and (ha_platform == "select" or (ha_platform == "sensor" and ha_device_class == "enum")))
            else None
        )

        return {
            "key": self.key,
            "device_sn": self.device_sn,
            "device_type": self.device_type,
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "value": self.value,
            "raw_value": self.raw_value,
            "raw_hex": raw_hex_str,
            "raw_bin": raw_bin_str,
            "units": self.units,
            "point_type": self.point_type,
            "is_enum": self.is_enum,
            "is_bitfield": self.is_bitfield,
            "bitmask_flags": self.bitmask_flags or (self.active_flags if self.is_bitfield else None),
            "flags_dict": self.flags_dict if self.is_bitfield else None,
            "substate": self.substate,
            "source": self.source.value,
            "access": self.access,
            "is_writable": self.is_writable,
            "modbus_writable": self.access == "RW",
            "is_mutation_blocked": self.is_mutation_blocked,
            "bounds": self.get_bounds(sf_value=sf_value),
            "is_scale_factor": self.is_scale_factor,
            "scale_factor_point": self.scale_factor_point,
            "sf": self.scale_factor_point,
            "offset": self.offset,
            "size": self.size,
            "mqtt_equivalent": self.mqtt_equivalent,
            "compound_key": self.compound_key,
            "is_compound_raw": self.is_compound_raw,
            "symbols": serialized_symbols,
            "ha_platform": ha_platform,
            "ha_device_class": ha_device_class,
            "ha_state_class": self.ha_hint.state_class if self.ha_hint else None,
            "ha_unit": self.ha_hint.unit_of_measurement if self.ha_hint else self.units,
            "ha_category": ha_category,
            "is_diagnostic": ha_category == "diagnostic",
            "ha_options": ha_options,
            "ha_suggested_display_precision": ha_precision,
            "model_id": self.model_id,
            "model_name": self.model_name,
            "model_label": self.model_label,
            "group_name": self.group_name,
            "group_index": self.group_index,
            "group_path": self.group_path,
            "group_label": self.group_label,
            "last_updated": self.last_updated,
            "data_age": round(max(0.0, time.time() - self.last_updated), 1) if self.last_updated > 0 else None,
        }


@dataclass
class UnifiedDevice:
    """Unified representation of a PWRcell device."""
    serial_number: str
    slave_id: Optional[int]
    device_type: str  # 'inverter', 'battery', 'pv_link', 'rebus_beacon', 'icm'
    model_name: str
    manufacturer: str
    version: str
    supported_models: List[int] = field(default_factory=list)
    fields: Dict[str, StateField] = field(default_factory=dict)
    online: bool = True
    last_seen: float = field(default_factory=time.time)
    last_error: Optional[str] = None
    consecutive_errors: int = 0

    def get_scale_factor_value(self, field: StateField) -> Optional[int]:
        if not field.scale_factor_point:
            return None
        fields_snapshot = dict(self.fields)
        parts = field.key.split(".")
        if len(parts) >= 2:
            group = parts[1]
            if getattr(field, "group_path", None):
                grp_sf_key = f"{self.device_type}.{group}.{field.group_path}.{field.scale_factor_point}"
                if grp_sf_key in fields_snapshot:
                    val = fields_snapshot[grp_sf_key].value
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        return int(val)
            sf_key = f"{self.device_type}.{group}.{field.scale_factor_point}"
            if sf_key in fields_snapshot:
                val = fields_snapshot[sf_key].value
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    return int(val)
        if getattr(field, "model_id", None) is not None:
            for f in fields_snapshot.values():
                if (
                    f.model_id == field.model_id
                    and f.name == field.scale_factor_point
                    and isinstance(f.value, (int, float))
                    and not isinstance(f.value, bool)
                ):
                    return int(f.value)
        for f in fields_snapshot.values():
            if f.name == field.scale_factor_point and isinstance(f.value, (int, float)) and not isinstance(f.value, bool):
                return int(f.value)
        return None

    def serialize_fields(self, category_overrides: Optional[Dict[str, str]] = None) -> Dict[str, dict]:
        fields_items = list(self.fields.items())
        return {
            f_key: f.to_dict(sf_value=self.get_scale_factor_value(f), category_overrides=category_overrides)
            for f_key, f in fields_items
        }

    def get_models_summary(self, catalog: Optional[ModelCatalog] = None) -> List[Dict[str, Any]]:
        cat = catalog or get_catalog()
        fields_values = list(self.fields.values())
        all_model_ids = set(self.supported_models)
        for f in fields_values:
            if f.model_id is not None:
                all_model_ids.add(f.model_id)

        result = []
        for mid in sorted(all_model_ids):
            m_def = cat.get_model(mid)
            pts_count = sum(1 for f in fields_values if f.model_id == mid)
            result.append({
                "model_id": mid,
                "name": m_def.name if m_def else f"model_{mid}",
                "label": m_def.label if m_def else f"Model {mid}",
                "desc": m_def.desc if m_def else "",
                "field_count": pts_count,
                "total_points": len(m_def.points) if m_def else 0,
            })
        return result

    def to_dict(self, catalog: Optional[ModelCatalog] = None) -> dict:
        models_summary = self.get_models_summary(catalog)
        return {
            "serial_number": self.serial_number,
            "slave_id": self.slave_id,
            "device_type": self.device_type,
            "model_name": self.model_name,
            "manufacturer": self.manufacturer,
            "version": self.version,
            "online": self.online,
            "last_seen": self.last_seen,
            "last_error": self.last_error,
            "consecutive_errors": self.consecutive_errors,
            "field_count": len(self.fields),
            "supported_models": self.supported_models,
            "models": models_summary,
            "model_count": len(models_summary),
        }


DEFAULT_MQTT_STALE_FALLBACK_SECONDS = 90.0


class StateStore:
    """Central state store managing all devices and field streams."""

    def __init__(
        self,
        catalog: Optional[ModelCatalog] = None,
        offset_file: Optional[Path] = None,
        mqtt_stale_fallback_seconds: float = DEFAULT_MQTT_STALE_FALLBACK_SECONDS,
    ):
        self.catalog = catalog or get_catalog()
        self.mqtt_stale_fallback_seconds = float(mqtt_stale_fallback_seconds)
        self.devices: Dict[str, UnifiedDevice] = {}  # serial_number -> UnifiedDevice
        self.devices_by_slave_id: Dict[int, UnifiedDevice] = {}
        self._listeners: List[Callable[[StateField], None]] = []
        self._compound_listeners: List[Callable[[CompoundFieldView], None]] = []
        self._monotonic_drop_counts: Dict[tuple[str, str], tuple[int, float]] = {}
        self._monotonic_offsets: Dict[tuple[str, str], float] = {}
        self._rejected_bounds_state: Dict[tuple[str, str], str] = {}
        self._offset_file = offset_file
        self._load_monotonic_offsets()
        self._lock = threading.RLock()

    def _get_offset_file(self) -> Path:
        if self._offset_file is not None:
            return self._offset_file
        from .config import data_dir
        return data_dir() / ".monotonic_offsets.json"

    def _load_monotonic_offsets(self):
        try:
            p = self._get_offset_file()
            if p.is_file():
                raw = json.loads(p.read_text(encoding="utf-8"))
                for k, v in raw.items():
                    if ":" in k and isinstance(v, (int, float)):
                        sn, f_key = k.split(":", 1)
                        self._monotonic_offsets[(sn, f_key)] = float(v)
        except Exception as e:
            logger.debug("Could not load monotonic counter offsets: %s", e)

    def _save_monotonic_offsets(self):
        try:
            p = self._get_offset_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            raw = {f"{sn}:{k}": v for (sn, k), v in self._monotonic_offsets.items() if v != 0.0}
            p.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug("Could not save monotonic counter offsets: %s", e)

    @staticmethod
    def _apply_monotonic_offset(val: Union[int, float], off: float) -> Union[int, float]:
        if isinstance(val, int) and (isinstance(off, int) or off.is_integer()):
            return int(val + off)
        return float(val + off)

    def register_device(
        self,
        serial_number: str,
        slave_id: Optional[int],
        device_type: str,
        model_name: str,
        manufacturer: str = "Generac",
        version: str = "",
        supported_models: Optional[List[int]] = None,
    ) -> UnifiedDevice:
        """Register or retrieve a unified device."""
        with self._lock:
            clean_sn = (serial_number or "").strip()
            if not clean_sn or clean_sn in ("0", "None"):
                clean_sn = f"SLAVE_{slave_id}" if slave_id is not None else f"UNKNOWN_{len(self.devices) + 1}"
            serial_number = clean_sn

            if serial_number in self.devices:
                dev = self.devices[serial_number]
                if slave_id is not None:
                    dev.slave_id = slave_id
                    self.devices_by_slave_id[slave_id] = dev
                if supported_models:
                    dev.supported_models = sorted(list(set(dev.supported_models + supported_models)))
                return dev

            dev = UnifiedDevice(
                serial_number=serial_number,
                slave_id=slave_id,
                device_type=device_type,
                model_name=model_name,
                manufacturer=manufacturer,
                version=version,
                supported_models=sorted(list(set(supported_models or []))),
            )
            self.devices[serial_number] = dev
            if slave_id is not None:
                self.devices_by_slave_id[slave_id] = dev
            return dev

    def set_supported_models(self, serial_number: str, model_ids: List[int]):
        """Update or add supported SunSpec models for a registered device."""
        with self._lock:
            dev = self.devices.get(serial_number)
            if dev:
                dev.supported_models = sorted(list(set(dev.supported_models + model_ids)))

    def set_device_online(
        self,
        serial_number: str,
        online: bool,
        error: Optional[str] = None,
        consecutive_errors: Optional[int] = None,
    ) -> bool:
        """Update device online/error tracking and return True if online state transitioned."""
        with self._lock:
            dev = self.get_device(serial_number)
            if not dev:
                return False
            changed = (dev.online != bool(online))
            dev.online = bool(online)
            if online:
                dev.last_error = None
                dev.consecutive_errors = 0
            else:
                if error is not None:
                    dev.last_error = error
                if consecutive_errors is not None:
                    dev.consecutive_errors = consecutive_errors
            return changed

    def update_device_metadata(
        self,
        serial_number: str,
        model_name: Optional[str] = None,
        version: Optional[str] = None,
    ):
        """Update device model_name and/or version under the state lock."""
        with self._lock:
            dev = self.devices.get(serial_number)
            if dev:
                if model_name:
                    dev.model_name = model_name
                if version:
                    dev.version = version

    def get_devices_snapshot(self) -> List[UnifiedDevice]:
        """Return a shallow list copy of registered devices under the state lock."""
        with self._lock:
            return list(self.devices.values())

    def get_device(self, serial_number: str) -> Optional[UnifiedDevice]:
        """Look up a registered device by serial number (exact or case-insensitive) under the state lock."""
        if not serial_number:
            return None
        with self._lock:
            dev = self.devices.get(serial_number)
            if dev is not None:
                return dev
            clean_sn = serial_number.strip().upper()
            for d in self.devices.values():
                if d.serial_number.strip().upper() == clean_sn:
                    return d
            return None

    def get_devices_by_type(self, device_type: str) -> List[UnifiedDevice]:
        with self._lock:
            return [d for d in self.devices.values() if d.device_type == device_type]

    def get_inverter(self) -> Optional[UnifiedDevice]:
        invs = self.get_devices_by_type("inverter")
        return invs[0] if invs else None

    def get_battery(self) -> Optional[UnifiedDevice]:
        bats = self.get_devices_by_type("battery")
        return bats[0] if bats else None

    def get_beacon(self) -> Optional[UnifiedDevice]:
        beacons = self.get_devices_by_type("rebus_beacon")
        return beacons[0] if beacons else None

    def find_fields(self, key: str) -> List[StateField]:
        """Find all StateField instances across all devices matching exact key or point suffix."""
        with self._lock:
            matched: List[StateField] = []
            devices_list = list(self.devices.values())
            for dev in devices_list:
                if key in dev.fields:
                    matched.append(dev.fields[key])

            if matched:
                return matched

            # Suffix match e.g. inverter.inverter_status.CTPow matching inverter.model_64208.CTPow
            parts = key.split(".")
            if len(parts) >= 3:
                target_dev_type = parts[0]
                target_point = parts[-1]
                for dev in devices_list:
                    if dev.device_type == target_dev_type:
                        for f_key, f_obj in list(dev.fields.items()):
                            if f_key.endswith(f".{target_point}") and f_obj.source != FieldSource.MQTT_PUSH:
                                matched.append(f_obj)
                                break
            return matched

    def _find_field(self, key: str) -> Optional[StateField]:
        """Find a StateField by exact key or by device_type + point_name suffix."""
        fields = self.find_fields(key)
        return fields[0] if fields else None

    def _find_device_field(self, dev: UnifiedDevice, key: str) -> Optional[StateField]:
        """Find a StateField on a specific device by exact key or point suffix."""
        if not dev:
            return None
        if key in dev.fields:
            return dev.fields[key]
        parts = key.split(".")
        if len(parts) >= 3:
            target_dev_type = parts[0]
            target_point = parts[-1]
            if dev.device_type == target_dev_type:
                for f_key, f_obj in list(dev.fields.items()):
                    if f_key.endswith(f".{target_point}") and f_obj.source != FieldSource.MQTT_PUSH:
                        return f_obj
        return None

    def get_compound_view(self, mapping_id: str, device_sn: Optional[str] = None) -> Optional[CompoundFieldView]:
        """Compute compound view for a specific mapping id on a target device.
        
        Surfaces all 3 values (latest, mqtt, modbus) while preserving underlying state.
        """
        reg = MappingRegistry.get_instance()
        m = reg.get_by_id(mapping_id)
        from .grouping import load_custom_groupings, is_field_excluded_from_mapping
        custom_data = load_custom_groupings()

        if not m:
            cdef = (custom_data.get("custom_concepts") or {}).get(mapping_id)
            if cdef:
                from .mapping import TelemetryMappingDef
                m = TelemetryMappingDef(
                    id=mapping_id,
                    label=cdef.get("label", mapping_id),
                    description=cdef.get("description", ""),
                    device_type=cdef.get("device_type", "inverter"),
                    unit=cdef.get("units") or cdef.get("unit", ""),
                    transform=cdef.get("transform", "none"),
                    ha_platform=cdef.get("ha_platform", "sensor"),
                    ha_device_class=cdef.get("ha_device_class"),
                    ha_state_class=cdef.get("ha_state_class"),
                    mqtt_fields=[],
                    modbus_fields=[],
                )
            else:
                logger.debug("get_compound_view: unknown mapping_id '%s' (device_sn=%s)", mapping_id, device_sn)
                return None

        # Determine target device
        target_dev = self.get_device(device_sn) if device_sn else None
        if target_dev and m.device_type and target_dev.device_type != m.device_type:
            logger.debug(
                "get_compound_view: mapping '%s' expects device_type=%s but device %s is %s",
                mapping_id,
                m.device_type,
                device_sn,
                target_dev.device_type,
            )
            return None

        if not target_dev:
            if m.mqtt_field and m.mqtt_field.startswith("inverter."):
                target_dev = self.get_inverter()
            elif m.mqtt_field and m.mqtt_field.startswith("battery."):
                target_dev = self.get_battery()
            elif m.mqtt_field and m.mqtt_field.startswith("rebus_beacon."):
                target_dev = self.get_beacon()

            if not target_dev:
                devs = self.get_devices_by_type(m.device_type)
                if devs:
                    target_dev = devs[0]
                else:
                    target_dev = self.get_inverter() or self.get_beacon()
        if not target_dev:
            logger.debug("get_compound_view: no target device found for mapping '%s' (device_sn=%s)", mapping_id, device_sn)
            return None

        target_sn = target_dev.serial_number if target_dev else ""

        # Gather custom overrides for this mapping
        overrides = custom_data.get("field_overrides", {}) or {}
        override_fields = [
            f_key.split(":", 1)[1] if ":" in f_key else f_key
            for f_key, tgt in overrides.items()
            if tgt == mapping_id and (":" not in f_key or f_key.split(":", 1)[0].strip().upper() == target_sn.upper())
        ]

        mqtt_cands = list(m.mqtt_fields)
        mb_cands = list(m.modbus_fields)
        for of in override_fields:
            if of.startswith(f"{target_dev.device_type}.live.") or ".live." in of:
                if of not in mqtt_cands:
                    mqtt_cands.append(of)
            else:
                if of not in mb_cands:
                    mb_cands.append(of)

        # 1. Lookup MQTT Field
        raw_mqtt_field = None
        for mf in mqtt_cands:
            raw_mqtt_field = self._find_device_field(target_dev, mf) or self._find_field(mf)
            if raw_mqtt_field:
                break
        if not raw_mqtt_field and m.mqtt_field:
            raw_mqtt_field = self._find_device_field(target_dev, m.mqtt_field) or self._find_field(m.mqtt_field)

        mqtt_field = raw_mqtt_field
        if mqtt_field:
            sn = getattr(mqtt_field, "device_sn", None) or target_sn
            if is_field_excluded_from_mapping(sn, mqtt_field.key, m.id, custom_data):
                mqtt_field = None

        mqtt_val = mqtt_field.value if mqtt_field else None
        mqtt_raw = mqtt_field.raw_value if mqtt_field else None
        mqtt_upd = mqtt_field.last_updated if mqtt_field else None
        mqtt_k = mqtt_field.key if mqtt_field else m.mqtt_field

        # 2. Lookup Modbus Field (primary candidate then alternatives)
        candidates = [
            cand_key for cand_key in mb_cands
            if not is_field_excluded_from_mapping(target_sn, cand_key, m.id, custom_data)
        ]

        should_sum = (
            m.transform in ("sum", "sum_all", "sum_devices")
            or m.id == "solar_power"
            or (any(c.startswith("pv_link.") for c in mb_cands) and m.mqtt_field == "inverter.live.solar_power_w")
        )

        mb_fields: List[StateField] = []
        chosen_cand_key = candidates[0] if candidates else m.modbus_field
        for cand_key in candidates:
            if should_sum:
                fields = self.find_fields(cand_key)
            else:
                f_single = self._find_device_field(target_dev, cand_key)
                fields = [f_single] if f_single else []
            valid_fields = [
                f for f in fields
                if not is_field_excluded_from_mapping(getattr(f, "device_sn", None) or target_sn, f.key, m.id, custom_data)
            ]
            if valid_fields and any(f.value is not None for f in valid_fields):
                mb_fields = valid_fields
                chosen_cand_key = cand_key
                break
        if not mb_fields and chosen_cand_key:
            if should_sum:
                fields = self.find_fields(chosen_cand_key)
            else:
                f_single = self._find_device_field(target_dev, chosen_cand_key)
                fields = [f_single] if f_single else []
            mb_fields = [
                f for f in fields
                if not is_field_excluded_from_mapping(getattr(f, "device_sn", None) or target_sn, f.key, m.id, custom_data)
            ]

        # Suppress compound view if all underlying fields were excluded or missing
        if not mqtt_field and not mb_fields:
            logger.debug(
                "get_compound_view: suppressed '%s' on %s (no unexcluded populated MQTT or Modbus fields; mqtt_cands=%s, mb_cands=%s)",
                mapping_id,
                target_sn,
                mqtt_cands,
                candidates,
            )
            return None

        mb_field = mb_fields[0] if mb_fields else None
        field_transforms = custom_data.get("field_transforms", {}) or {}

        if should_sum and mb_fields:
            num_vals = [f.value for f in mb_fields if isinstance(f.value, (int, float))]
            mb_raw = sum(num_vals) if num_vals else (0.0 if mb_fields else None)
            mb_upd = max((f.last_updated for f in mb_fields), default=None)
            mb_k = chosen_cand_key
            eff_transform = (
                field_transforms.get(f"{target_sn}:{mb_k}")
                or field_transforms.get(mb_k)
                or (custom_data.get("custom_concepts", {}).get(m.id, {}) or {}).get("transform")
                or m.transform
            )
            if eff_transform and eff_transform not in ("sum", "sum_all", "sum_devices"):
                mb_val = apply_transform(mb_raw, eff_transform)
            else:
                mb_val = mb_raw
        else:
            mb_raw = mb_field.value if mb_field else None
            mb_upd = mb_field.last_updated if mb_field else None
            mb_k = mb_field.key if mb_field else chosen_cand_key
            eff_transform = (
                field_transforms.get(f"{target_sn}:{mb_k}")
                or field_transforms.get(mb_k)
                or (custom_data.get("custom_concepts", {}).get(m.id, {}) or {}).get("transform")
                or m.transform
            )
            mb_val = apply_transform(mb_raw, eff_transform)

        key = f"{target_dev.device_type}.compound.{m.id}"

        # 3. Determine Latest Value (only considering sources with non-None values)
        # If MQTT is selected, all Modbus updates for this grouped entity must be ignored.
        pref_sources = custom_data.get("preferred_sources", {}) or {}
        pref_key = (
            pref_sources.get(f"{target_sn}:{m.id}")
            or pref_sources.get(f"{target_sn}:{key}")
            or pref_sources.get(m.id)
            or pref_sources.get(key)
        )
        is_modbus_preferred = bool(
            pref_key and (
                pref_key == "MODBUS"
                or pref_key == mb_k
                or any(pref_key == c for c in candidates)
            )
        )

        has_mqtt_val = mqtt_val is not None and mqtt_upd is not None
        has_mb_val = mb_val is not None and mb_upd is not None
        mqtt_stale_fallback = False

        if not is_modbus_preferred and has_mqtt_val:
            mqtt_is_stale = (
                has_mb_val
                and mb_upd > mqtt_upd
                and (mb_upd - mqtt_upd) > self.mqtt_stale_fallback_seconds
            )
            if mqtt_is_stale:
                # MQTT push is stale relative to live Modbus polling; fail over temporarily.
                latest_val = mb_val
                latest_src = FieldSource.MODBUS_POLL.value
                latest_upd = mb_upd
                mqtt_stale_fallback = True
            else:
                # MQTT is selected and fresh: ignore Modbus updates for this grouped sensor's active value
                latest_val = mqtt_val
                latest_src = FieldSource.MQTT_PUSH.value
                latest_upd = mqtt_upd
        elif is_modbus_preferred and has_mb_val:
            # Modbus explicitly preferred
            latest_val = mb_val
            latest_src = FieldSource.MODBUS_POLL.value
            latest_upd = mb_upd
        elif has_mb_val:
            # Fallback to Modbus when MQTT telemetry is not available
            latest_val = mb_val
            latest_src = FieldSource.MODBUS_POLL.value
            latest_upd = mb_upd
        elif has_mqtt_val:
            latest_val = mqtt_val
            latest_src = FieldSource.MQTT_PUSH.value
            latest_upd = mqtt_upd
        else:
            latest_val = None
            latest_src = "NONE"
            latest_upd = max(mqtt_upd or 0.0, mb_upd or 0.0)

        # Compute delta and match percentage
        if m.id == "inverter_state":
            ha_device_class = "enum"
            def _to_state_name(val):
                if val is None:
                    return None
                val_int = None
                if isinstance(val, int):
                    val_int = val
                elif isinstance(val, str) and val.isdigit():
                    val_int = int(val)
                if val_int is not None:
                    from .mqtt import INVERTER_STATE_NAMES
                    pt_st = self.catalog.get_point(64207, "St") if self.catalog else None
                    sym = pt_st.lookup_symbol(val_int) if pt_st else None
                    if sym:
                        return sym.name
                    if val_int in INVERTER_STATE_NAMES:
                        return INVERTER_STATE_NAMES[val_int]
                    return f"STATE_{val_int}"
                return val

            mb_val = _to_state_name(mb_val)
            mqtt_val = _to_state_name(mqtt_val)
            latest_val = _to_state_name(latest_val)
        elif m.id == "system_mode":
            from .controls import SUNSPEC_SYS_MD_NAMES
            def _to_mode_name(val):
                if val is None:
                    return None
                val_int = None
                if isinstance(val, int):
                    val_int = val
                elif isinstance(val, str) and val.isdigit():
                    val_int = int(val)
                if val_int is not None:
                    return SUNSPEC_SYS_MD_NAMES.get(val_int, f"MODE_{val_int}")
                if isinstance(val, str):
                    val_upper = val.strip().upper()
                    alias_map = {"GRID_CONNECT": "GRID_TIE", "FULL_EXPORT": "SELL", "ARBITRAGE": "REMOTE_ARBITRAGE"}
                    return alias_map.get(val_upper, val_upper)
                return val

            mb_val = _to_mode_name(mb_val)
            mqtt_val = _to_mode_name(mqtt_val)
            latest_val = _to_mode_name(latest_val)

        delta = None
        match_pct = None
        if isinstance(mqtt_val, (int, float)) and isinstance(mb_val, (int, float)):
            delta = abs(mqtt_val - mb_val)
            denom = max(abs(mqtt_val), abs(mb_val), 1.0)
            match_pct = max(0.0, 100.0 - (delta / denom * 100.0))

        is_writable = False
        if m.id == "system_mode":
            is_writable = True
        elif mb_field and mb_field.is_writable:
            is_writable = True
        else:
            for cand_key in candidates:
                pt_def = self.catalog.get_point_for_field(cand_key) if self.catalog else None
                if pt_def and pt_def.is_writable:
                    is_writable = True
                    break

        options = None
        if m.id == "system_mode":
            from .controls import get_canonical_system_operating_modes
            canonical_modes = get_canonical_system_operating_modes(self.catalog)
            options = sorted(list(canonical_modes.keys()))
        elif m.id == "inverter_state":
            ha_device_class = "enum"
            from .mqtt import INVERTER_STATE_NAMES
            pt_64207 = self.catalog.get_point(64207, "St") if self.catalog else None
            if pt_64207 and pt_64207.symbols:
                options = [s.name for s in sorted(pt_64207.symbols, key=lambda x: x.value)]
            elif mb_field and mb_field.ha_hint and mb_field.ha_hint.options:
                options = mb_field.ha_hint.options
            elif mqtt_field and mqtt_field.ha_hint and mqtt_field.ha_hint.options:
                options = mqtt_field.ha_hint.options
            elif INVERTER_STATE_NAMES:
                options = sorted(list(set(INVERTER_STATE_NAMES.values())))
        elif mb_field and mb_field.ha_hint and mb_field.ha_hint.options:
            options = mb_field.ha_hint.options
        elif mqtt_field and mqtt_field.ha_hint and mqtt_field.ha_hint.options:
            options = mqtt_field.ha_hint.options
        elif is_writable:
            for cand_key in candidates:
                pt_def = self.catalog.get_point_for_field(cand_key) if self.catalog else None
                if pt_def and pt_def.symbols:
                    options = [s.name for s in sorted(pt_def.symbols, key=lambda x: x.value)]
                    break

        ha_platform = m.ha_platform
        ha_device_class = "enum" if m.id == "inverter_state" else m.ha_device_class
        if not ha_device_class:
            if mqtt_field and mqtt_field.ha_hint and mqtt_field.ha_hint.device_class:
                ha_device_class = mqtt_field.ha_hint.device_class
            elif mb_field and mb_field.ha_hint and mb_field.ha_hint.device_class:
                ha_device_class = mb_field.ha_hint.device_class
        ha_state_class = m.ha_state_class
        if is_writable:
            if options or m.ha_device_class == "enum" or m.id == "system_mode":
                ha_platform = "select"
                ha_device_class = None
                ha_state_class = None
            elif m.unit and m.unit != "":
                ha_platform = "number"
                ha_state_class = None

        precision = None
        if ha_platform == "sensor" and ha_device_class != "enum":
            u = (m.unit or (mb_field.units if mb_field else (mqtt_field.units if mqtt_field else "")) or "").strip()
            cands: List[int] = []
            base_p = get_suggested_precision(u, device_class=ha_device_class, point_name=m.id)
            if base_p is not None:
                cands.append(base_p)
            if latest_src != FieldSource.MQTT_PUSH.value:
                if mb_fields:
                    for mbf in mb_fields:
                        if getattr(mbf, "is_enum", False) or getattr(mbf, "is_bitfield", False) or getattr(mbf, "point_type", None) == "string":
                            continue
                        mbf_sf = target_dev.get_scale_factor_value(mbf)
                        mbf_prec = get_suggested_precision(
                            u or mbf.units,
                            device_class=ha_device_class,
                            point_name=mbf.name,
                            sf_value=mbf_sf,
                            sf_name=mbf.scale_factor_point,
                        )
                        if mbf_prec is not None:
                            cands.append(mbf_prec)
                        hint_p = getattr(mbf.ha_hint, "suggested_display_precision", None) if mbf.ha_hint else None
                        if hint_p is not None:
                            cands.append(hint_p)
                elif self.catalog:
                    for cand_key in candidates:
                        pt_d = self.catalog.get_point_for_field(cand_key)
                        if pt_d and not pt_d.is_enum and not pt_d.is_bitfield and pt_d.type != "string":
                            cand_p = get_suggested_precision(
                                u or pt_d.units,
                                device_class=ha_device_class,
                                point_name=pt_d.name,
                                sf_name=pt_d.sf,
                            )
                            if cand_p is not None:
                                cands.append(cand_p)
                if eff_transform == "wh_to_kwh":
                    cands.append(3)
            precision = max(cands) if cands else None

        sources: List[ConceptSource] = []
        if mqtt_field:
            sources.append(
                ConceptSource(
                    source_type="MQTT",
                    source_id="MQTT",
                    field_key=mqtt_k,
                    name=mqtt_field.name,
                    label=f"{mqtt_field.label} (MQTT)",
                    value=mqtt_val,
                    raw_value=mqtt_raw,
                    units=mqtt_field.units,
                    is_writable=False,
                    is_optimal=(latest_src == FieldSource.MQTT_PUSH.value),
                    device_sn=mqtt_field.device_sn if mqtt_field else target_sn,
                )
            )
        elif m.mqtt_field and not is_field_excluded_from_mapping(target_sn, m.mqtt_field, m.id, custom_data):
            sources.append(
                ConceptSource(
                    source_type="MQTT",
                    source_id="MQTT",
                    field_key=m.mqtt_field,
                    name=m.mqtt_field.split(".")[-1],
                    label=f"{m.label} (MQTT)",
                    value=None,
                    raw_value=None,
                    units=m.unit,
                    is_writable=False,
                    is_optimal=False,
                    device_sn=target_sn,
                )
            )

        if mb_field:
            sources.append(
                ConceptSource(
                    source_type="SUNSPEC",
                    source_id=f"M{mb_field.model_id}" if mb_field.model_id else "SunSpec",
                    field_key=mb_k,
                    name=mb_field.name,
                    label=f"{mb_field.label} (Modbus)",
                    model_id=mb_field.model_id,
                    model_name=mb_field.model_name,
                    value=mb_val,
                    raw_value=mb_raw,
                    units=mb_field.units,
                    is_writable=mb_field.is_writable,
                    transform=eff_transform if eff_transform != "none" else None,
                    is_optimal=(latest_src == FieldSource.MODBUS_POLL.value),
                    device_sn=mb_field.device_sn if mb_field else target_sn,
                )
            )

        active_k = mqtt_k if latest_src == FieldSource.MQTT_PUSH.value else mb_k

        c_view = ConceptView(
            id=key,
            concept_key=m.id,
            device_sn=target_dev.serial_number,
            device_type=target_dev.device_type,
            name=m.id,
            label=m.label,
            description=m.description,
            units=m.unit or (mb_field.units if mb_field else (mqtt_field.units if mqtt_field else None)),
            sources=sources,
            active_source_key=active_k,
            latest_value=latest_val,
            latest_source=latest_src,
            latest_updated=latest_upd,
            mqtt_stale_fallback=mqtt_stale_fallback,
            delta=delta,
            match_pct=match_pct,
            modbus_candidates=candidates,
            is_writable=is_writable,
            ha_platform=ha_platform,
            ha_device_class=ha_device_class,
            ha_state_class=ha_state_class,
            ha_unit=m.unit,
            ha_options=options,
            ha_suggested_display_precision=precision,
        )
        from .ha import get_effective_ha_category, get_effective_ha_platform
        if c_view.bounds is None:
            if options:
                c_view.bounds = c_view.get_bounds()
            elif mb_field is not None:
                mb_sf = target_dev.get_scale_factor_value(mb_field) if hasattr(target_dev, "get_scale_factor_value") else None
                c_view.bounds = mb_field.get_bounds(sf_value=mb_sf)
        if c_view.is_mutation_blocked:
            c_view.is_writable = False
        c_view.ha_platform = get_effective_ha_platform(c_view)
        if c_view.ha_platform == "sensor" and c_view.ha_device_class != "enum":
            c_view.ha_options = None
        c_view.ha_category = get_effective_ha_category(c_view, target_dev.serial_number)
        return c_view

    def get_compound_views(self, device_sn: Optional[str] = None) -> List[CompoundFieldView]:
        """Compute all compound views, optionally filtered by device_sn."""
        reg = MappingRegistry.get_instance()
        from .grouping import load_custom_groupings
        custom_data = load_custom_groupings()
        custom_concepts = custom_data.get("custom_concepts", {}) or {}

        views: List[CompoundFieldView] = []
        target_devices = [self.get_device(device_sn)] if device_sn else self.get_devices_snapshot()
        for dev in target_devices:
            if not dev:
                continue
            for m in reg.get_all():
                if m.device_type == dev.device_type:
                    view = self.get_compound_view(m.id, device_sn=dev.serial_number)
                    if view:
                        views.append(view)
            for cid, cdef in custom_concepts.items():
                if "*" in str(cid):
                    continue
                c_dev_type = cdef.get("device_type", dev.device_type)
                if c_dev_type == dev.device_type and not reg.get_by_id(cid):
                    view = self.get_compound_view(cid, device_sn=dev.serial_number)
                    if view:
                        views.append(view)
        return views

    def refresh_compound_links(self, device_sn: Optional[str] = None) -> None:
        """Re-evaluate compound_key and mqtt_equivalent on existing StateFields after grouping changes."""
        from .grouping import load_custom_groupings, is_field_excluded_from_mapping
        custom_data = load_custom_groupings()
        reg = MappingRegistry.get_instance()
        mb_to_mqtt = reg.get_modbus_to_mqtt_map()
        raw_to_comp = reg.get_raw_to_compound_map()
        overrides = custom_data.get("field_overrides", {}) or {}

        with self._lock:
            target_devs = [self.get_device(device_sn)] if device_sn else list(self.devices.values())
            for dev in target_devs:
                if not dev:
                    continue
                sn_clean = dev.serial_number.strip().upper()
                for f_key, f_obj in dev.fields.items():
                    if getattr(f_obj, "group_path", None):
                        f_obj.mqtt_equivalent = None
                        f_obj.compound_key = None
                        f_obj.is_compound_raw = False
                        continue
                    mqtt_eq = mb_to_mqtt.get(f_key)
                    c_key = raw_to_comp.get(f_key) or (raw_to_comp.get(mqtt_eq) if mqtt_eq else None)
                    qual_key = f"{sn_clean}:{f_key}"
                    override_target = overrides.get(qual_key, overrides.get(f_key))
                    if override_target and str(override_target).strip().lower() not in ("", "null", "none", "standalone", "ungrouped"):
                        c_key = f"{dev.device_type}.compound.{str(override_target).strip()}"
                    elif c_key:
                        cid = c_key.split(".")[-1]
                        if is_field_excluded_from_mapping(dev.serial_number, f_key, cid, custom_data):
                            c_key = None
                            mqtt_eq = None
                    elif override_target and str(override_target).strip().lower() in ("", "null", "none", "standalone", "ungrouped"):
                        c_key = None
                        mqtt_eq = None
                    f_obj.mqtt_equivalent = mqtt_eq
                    f_obj.compound_key = c_key
                    f_obj.is_compound_raw = bool(c_key)

    def get_unified_fields(
        self,
        device_sn: str,
        preferred_sources: Optional[Dict[str, str]] = None,
        ha_selected_keys: Optional[Set[str]] = None,
        category_overrides: Optional[Dict[str, str]] = None,
    ) -> List[Any]:
        """Compute unified semantic field groups for a device, grouping duplicate metrics across models."""
        from .optimizer import group_device_fields
        with self._lock:
            dev = self.devices.get(device_sn)
            if not dev:
                clean_sn = device_sn.strip().upper()
                for d in self.devices.values():
                    if d.serial_number.strip().upper() == clean_sn:
                        dev = d
                        break
            if not dev:
                return []
            return group_device_fields(
                dev,
                mapping_registry=MappingRegistry.get_instance(),
                ha_selected_keys=ha_selected_keys,
                preferred_sources=preferred_sources,
                category_overrides=category_overrides,
            )

    def subscribe_compound(self, listener: Callable[[CompoundFieldView], None]):
        """Register a callback for compound view updates."""
        with self._lock:
            self._compound_listeners.append(listener)

    def unsubscribe_compound(self, listener: Callable[[CompoundFieldView], None]):
        """Unregister a callback for compound view updates."""
        with self._lock:
            if listener in self._compound_listeners:
                self._compound_listeners.remove(listener)

    def notify_field_change(self, field_obj: StateField):
        """Notify registered listeners of a field change."""
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(field_obj)
            except Exception as e:
                logger.warning("Error in state change listener: %s", e)

    def notify_compound_change(self, c_view: Any):
        """Notify registered compound listeners of a compound view change."""
        with self._lock:
            compound_listeners = list(self._compound_listeners)
        for listener in compound_listeners:
            try:
                listener(c_view)
            except Exception as e:
                logger.warning("Error in compound change listener: %s", e)

    def _resolve_model_metadata(self, sub_group, model_id, model_name, model_label):
        """Resolve SunSpec model metadata from the sub-group name when not explicitly provided."""
        if model_id is not None or not sub_group:
            return model_id, model_name, model_label
        if sub_group == "live":
            return model_id, "live", "Push Telemetry"
        if sub_group == "compound":
            return model_id, "compound", "Merged Telemetry"
        base_group = sub_group.split(".", 1)[0] if "." in sub_group else sub_group
        cat_model = self.catalog.get_model_by_name(base_group)
        if not cat_model and base_group.startswith("model_"):
            try:
                cat_model = self.catalog.get_model(int(base_group[6:]))
            except ValueError:
                pass
        if cat_model:
            return cat_model.model_id, cat_model.name, cat_model.label
        return model_id, model_name, model_label

    def _process_counter_monotonicity(
        self, dev: UnifiedDevice, key: str, name: str, existing: Optional[StateField],
        value: Any, units: Optional[str], ha_hint: Optional[HomeAssistantHint]
    ) -> Tuple[Any, bool]:
        """Monotonicity and baseline offset protection for total_increasing energy counters.

        Prevents negative deltas and negative solar generation spikes in Home Assistant statistics:
        - Minor backward drops (e.g. PV Link dawn brownout uncommitted RAM loss of 5–500 Wh)
          are converted into a cumulative baseline offset after debounce (2 consecutive readings).
          The offset is added to all subsequent readings so power generation is never masked!
        - Clean resets to zero (e.g. daily session resets on PV Links or meter resets) are accepted
          after a brief debounce (3 consecutive readings of <= 1 Wh), resetting any accumulated offset.
        - Major baseline drops (>90% reduction, e.g. device replacement) are accepted after debounce
          (3 consecutive readings), resetting the offset.
        - Negative counter values are corrupt/invalid and always suppressed.

        Returns (adjusted_value, suppress_update).
        """
        is_total_inc = (
            (ha_hint and ha_hint.state_class == "total_increasing")
            or (units in ("Wh", "kWh") and not name.endswith("_w"))
        )
        if not (is_total_inc and isinstance(value, (int, float))):
            return value, False

        device_sn = dev.serial_number
        drop_key = (device_sn, key)
        current_offset = self._monotonic_offsets.get(drop_key, 0.0)

        # Negative energy reading is corrupt/invalid for cumulative energy; always suppress
        if value < 0:
            dev_info = f" on {dev.serial_number}" + (f" (slave {dev.slave_id})" if dev.slave_id is not None else "")
            logger.warning(
                "Suppressed negative reading in cumulative energy counter %s%s (%s -> %s)",
                key, dev_info, existing.value if existing else "None", value,
            )
            return (existing.value if existing else value), True

        # Apply active offset to incoming candidate value
        cand_val = self._apply_monotonic_offset(value, current_offset) if current_offset != 0.0 else value

        if existing is None or not isinstance(existing.value, (int, float)) or existing.value <= 0:
            return cand_val, False

        if cand_val >= existing.value:
            # Monotonic increase or steady; clear any pending drop debounce
            self._monotonic_drop_counts.pop(drop_key, None)
            return cand_val, False

        # cand_val < existing.value -> a backward drop is observed
        dev_info = f" on {dev.serial_number}" + (f" (slave {dev.slave_id})" if dev.slave_id is not None else "")
        prev_count, prev_cand = self._monotonic_drop_counts.get(drop_key, (0, 0.0))

        # 1. Clean reset to zero (e.g. daily session reset on PV Links or meter reset)
        is_zero_reset = (value == 0 or (0.0 < value <= 1.0 and existing.value > 10.0))
        if is_zero_reset:
            if prev_count > 0 and (0.0 <= prev_cand <= 1.0):
                new_count = prev_count + 1
            else:
                new_count = 1

            if new_count >= 3:
                logger.info(
                    "Accepted reset to zero in cumulative energy counter %s%s after %d consecutive readings (%s -> %s)",
                    key, dev_info, new_count, existing.value, value,
                )
                self._monotonic_drop_counts.pop(drop_key, None)
                if current_offset != 0.0:
                    self._monotonic_offsets.pop(drop_key, None)
                    self._save_monotonic_offsets()
                return value, False

            if prev_count == 0:
                logger.debug(
                    "Debouncing reset to zero in cumulative energy counter %s%s (%s -> %s)",
                    key, dev_info, existing.value, value,
                )
            self._monotonic_drop_counts[drop_key] = (new_count, float(value))
            return existing.value, True

        # 2. Major baseline drop (>90% reduction, e.g. device replacement)
        is_major_drop = (existing.value > 100.0 and cand_val < 0.1 * existing.value)
        if is_major_drop:
            if prev_count > 0 and cand_val >= prev_cand * 0.9:
                new_count = prev_count + 1
            else:
                new_count = 1

            if new_count >= 3:
                logger.warning(
                    "Accepted reset/lower baseline in cumulative energy counter %s%s after %d consecutive readings (%s -> %s)",
                    key, dev_info, new_count, existing.value, cand_val,
                )
                self._monotonic_drop_counts.pop(drop_key, None)
                if current_offset != 0.0:
                    self._monotonic_offsets.pop(drop_key, None)
                    self._save_monotonic_offsets()
                return cand_val, False

            if prev_count == 0:
                logger.warning(
                    "Suppressed major drop in cumulative energy counter %s%s (%s -> %s)",
                    key, dev_info, existing.value, cand_val,
                )
            self._monotonic_drop_counts[drop_key] = (new_count, float(cand_val))
            return existing.value, True

        # 3. Minor backward drop (e.g. PV Link dawn brownout uncommitted RAM loss):
        # Debounce for 2 consecutive readings. Once confirmed, add the lost delta to the offset.
        lost_delta = float(existing.value) - float(cand_val)
        if prev_count > 0 and abs(float(prev_cand) - float(cand_val)) <= max(10.0, lost_delta * 0.1):
            new_count = prev_count + 1
        else:
            new_count = 1

        if new_count >= 2:
            new_offset = current_offset + lost_delta
            self._monotonic_offsets[drop_key] = new_offset
            self._save_monotonic_offsets()
            self._monotonic_drop_counts.pop(drop_key, None)
            adjusted_value = self._apply_monotonic_offset(value, new_offset)
            logger.info(
                "Applied cumulative baseline offset +%s to %s%s after dawn brownout drop (%s -> raw %s, reported %s)",
                lost_delta, key, dev_info, existing.value, value, adjusted_value,
            )
            return adjusted_value, False

        # First reading of minor backward drop: hold previous value during debounce
        logger.debug(
            "Debouncing minor backward drop in cumulative energy counter %s%s (%s -> %s, lost delta %s)",
            key, dev_info, existing.value, cand_val, lost_delta,
        )
        self._monotonic_drop_counts[drop_key] = (new_count, float(cand_val))
        return existing.value, True

    def _should_suppress_counter_drop(self, dev, key, name, existing, value, units, ha_hint) -> bool:
        """Deprecated compatibility wrapper around _process_counter_monotonicity."""
        _, suppress = self._process_counter_monotonicity(dev, key, name, existing, value, units, ha_hint)
        return suppress

    @staticmethod
    def _build_field(dev, key, existing, *, name, label, description, value, raw_value, units, source,
                     access, symbols, point_type, is_enum, is_bitfield, bitmask_flags, is_scale_factor,
                     scale_factor_point, offset, size, ha_hint, model_id, model_name, model_label,
                     mqtt_eq, c_key, substate=None, group_name=None, group_index=None,
                     group_path=None, group_label=None) -> StateField:
        """Create a new StateField, or merge incoming metadata over an existing one."""
        def pick(new, old_attr):
            if new is not None or existing is None:
                return new
            return getattr(existing, old_attr)

        if existing is None:
            merged_label = label
            merged_access = access
            merged_size = size
            merged_bitfield = bool(is_bitfield)
            merged_flags = bitmask_flags or (value if (is_bitfield and isinstance(value, list)) else None)
        else:
            merged_label = label if (label and label != existing.name) else existing.label
            merged_access = access if (access != "R" or existing.access == "R") else existing.access
            merged_size = size if (size != 1 or existing.size == 1) else existing.size
            merged_bitfield = bool(pick(is_bitfield, "is_bitfield"))
            if bitmask_flags is not None:
                merged_flags = bitmask_flags
            elif merged_bitfield and isinstance(value, list):
                merged_flags = value
            else:
                merged_flags = existing.bitmask_flags

        merged_pt_type = pick(point_type, "point_type")
        raw_units = pick(units, "units")
        from .catalog import normalize_ha_unit, is_diagnostic_point
        merged_units = normalize_ha_unit(raw_units)
        if merged_label:
            merged_label = merged_label.strip()

        merged_substate = pick(substate, "substate")
        if merged_substate is None and isinstance(raw_value, int) and (pick(is_enum, "is_enum") or (symbols and not merged_bitfield)):
            sym_list = pick(symbols, "symbols")
            if sym_list:
                non_zero = []
                for s in sym_list:
                    s_v = s.get("value") if isinstance(s, dict) else getattr(s, "value", None)
                    if s_v is not None and s_v != 0:
                        non_zero.append(s_v)
                if non_zero and all(v % 16 == 0 for v in non_zero):
                    merged_substate = raw_value & 0x000F

        merged_ha_hint = pick(ha_hint, "ha_hint")
        eff_group_path = pick(group_path, "group_path")
        merged_is_enum = bool(pick(is_enum, "is_enum"))
        merged_sf_point = pick(scale_factor_point, "scale_factor_point")
        if not merged_ha_hint:
            inf_d, inf_s = infer_ha_classes(units=merged_units, name=name, platform="sensor")
            cat = "diagnostic" if (eff_group_path or is_diagnostic_point(name, model_id)) else None
            if inf_d or inf_s or cat:
                sugg_prec = None
                if not merged_is_enum and not merged_bitfield and merged_pt_type != "string":
                    sugg_prec = get_suggested_precision(
                        merged_units,
                        device_class=inf_d,
                        point_name=name,
                        sf_name=merged_sf_point,
                    )
                merged_ha_hint = HomeAssistantHint(
                    platform="sensor",
                    device_class=inf_d,
                    state_class=inf_s,
                    unit_of_measurement=merged_units,
                    entity_category=cat,
                    suggested_display_precision=sugg_prec,
                )

        return StateField(
            key=key,
            device_sn=dev.serial_number,
            device_type=dev.device_type,
            name=name,
            label=merged_label,
            description=description if (description or existing is None) else existing.description,
            value=value,
            raw_value=raw_value,
            units=merged_units,
            point_type=merged_pt_type,
            is_enum=bool(pick(is_enum, "is_enum")),
            is_bitfield=merged_bitfield,
            bitmask_flags=merged_flags,
            substate=merged_substate,
            source=pick(source, "source"),
            access=merged_access,
            symbols=pick(symbols, "symbols"),
            is_scale_factor=is_scale_factor_point(
                name=name,
                point_type=merged_pt_type,
                label=merged_label,
                explicit=bool(is_scale_factor or (existing and existing.is_scale_factor)),
            ),
            scale_factor_point=pick(scale_factor_point, "scale_factor_point"),
            offset=pick(offset, "offset"),
            size=merged_size,
            mqtt_equivalent=mqtt_eq,
            compound_key=c_key,
            is_compound_raw=bool(c_key),
            ha_hint=merged_ha_hint,
            model_id=pick(model_id, "model_id"),
            model_name=pick(model_name, "model_name"),
            model_label=pick(model_label, "model_label"),
            group_name=pick(group_name, "group_name"),
            group_index=pick(group_index, "group_index"),
            group_path=eff_group_path,
            group_label=pick(group_label, "group_label"),
            last_updated=time.time(),
        )

    def set_field(
        self,
        device_sn: str,
        name: str,
        label: str = "",
        description: str = "",
        value: Any = None,
        raw_value: Any = None,
        units: Optional[str] = None,
        source: FieldSource = FieldSource.MODBUS_POLL,
        access: str = "R",
        symbols: Optional[List[Any]] = None,
        point_type: Optional[str] = None,
        is_enum: Optional[bool] = None,
        is_bitfield: Optional[bool] = None,
        bitmask_flags: Optional[List[str]] = None,
        substate: Optional[int] = None,
        is_scale_factor: bool = False,
        scale_factor_point: Optional[str] = None,
        offset: Optional[int] = None,
        size: int = 1,
        ha_hint: Optional[HomeAssistantHint] = None,
        sub_group: Optional[str] = None,
        model_id: Optional[int] = None,
        model_name: Optional[str] = None,
        model_label: Optional[str] = None,
        group_name: Optional[str] = None,
        group_index: Optional[int] = None,
        group_path: Optional[str] = None,
        group_label: Optional[str] = None,
    ) -> StateField:
        """Set a field value, notify listeners and compound subscribers if changed."""
        with self._lock:
            dev = self.devices.get(device_sn)
            if not dev:
                raise ValueError(f"Device with serial number {device_sn} not registered")

            if sub_group == "live" and source == FieldSource.MODBUS_POLL:
                source = FieldSource.MQTT_PUSH

            if not label:
                label = name

            model_id, model_name, model_label = self._resolve_model_metadata(
                sub_group, model_id, model_name, model_label
            )

            if model_id is not None and model_id not in dev.supported_models:
                dev.supported_models = sorted(list(set(dev.supported_models + [model_id])))

            group_prefix = f"{sub_group}." if sub_group else ""
            if group_path:
                clean_gp = group_path.strip(".")
                if sub_group and (sub_group == clean_gp or sub_group.endswith(f".{clean_gp}")):
                    key = f"{dev.device_type}.{group_prefix}{name}"
                else:
                    key = f"{dev.device_type}.{group_prefix}{clean_gp}.{name}"
                mqtt_eq = None
                c_key = None
            else:
                key = f"{dev.device_type}.{group_prefix}{name}"
                mb_to_mqtt = get_active_modbus_to_mqtt_mapping()
                raw_to_comp = get_active_raw_to_compound_mapping()
                mqtt_eq = mb_to_mqtt.get(key)
                c_key = raw_to_comp.get(key) or (raw_to_comp.get(mqtt_eq) if mqtt_eq else None)
                if c_key:
                    from .grouping import is_field_excluded_from_mapping
                    cid = c_key.split(".")[-1]
                    if is_field_excluded_from_mapping(dev.serial_number, key, cid):
                        c_key = None
                        mqtt_eq = None

            existing = dev.fields.get(key)
            reject_key = (dev.serial_number, key)
            eff_pt_type = point_type if point_type is not None else (existing.point_type if existing else None)

            if isinstance(raw_value, float) and (math.isnan(raw_value) or math.isinf(raw_value)):
                raw_value = None

            # Validate value against physical plausibility, suppressing vendor pseudo-sentinels and repeat warnings
            if value is not None:
                eff_units = units if units is not None else (existing.units if existing else None)
                eff_device_class = (
                    ha_hint.device_class
                    if (ha_hint and ha_hint.device_class)
                    else (existing.ha_hint.device_class if (existing and existing.ha_hint) else None)
                )
                validated_val, rejected_label = _check_field_bounds(
                    value,
                    units=eff_units,
                    device_class=eff_device_class,
                    name=name,
                    device_type=dev.device_type,
                )
                if rejected_label is not None:
                    orig_val = value
                    value = None
                    if rejected_label != "overflow" and is_vendor_pseudo_sentinel(raw_value, eff_pt_type):
                        orig_raw = raw_value
                        raw_value = None
                        if self._rejected_bounds_state.get(reject_key) != "pseudo_sentinel":
                            self._rejected_bounds_state[reject_key] = "pseudo_sentinel"
                            logger.debug(
                                "Treated out-of-bounds %s vendor pseudo-sentinel raw=%s (scaled=%s %s) as unimplemented for %s on %s",
                                rejected_label,
                                orig_raw,
                                orig_val,
                                eff_units,
                                key,
                                dev.serial_number,
                            )
                    elif rejected_label != "overflow":
                        if self._rejected_bounds_state.get(reject_key) != "bounds":
                            self._rejected_bounds_state[reject_key] = "bounds"
                            logger.warning(
                                "Rejected out-of-bounds %s reading %s for %s (%s) on %s (suppressing repeat warnings until valid)",
                                rejected_label,
                                orig_val,
                                name,
                                eff_units,
                                dev.serial_number,
                            )
                        else:
                            logger.debug(
                                "Rejected repeated out-of-bounds %s reading %s for %s (%s) on %s",
                                rejected_label,
                                orig_val,
                                name,
                                eff_units,
                                dev.serial_number,
                            )
                else:
                    value = validated_val
                    prev_state = self._rejected_bounds_state.pop(reject_key, None)
                    if prev_state == "bounds":
                        logger.info(
                            "Field %s on %s recovered to valid reading %s (%s)",
                            key,
                            dev.serial_number,
                            value,
                            eff_units,
                        )

            if raw_value is None and value is not None:
                raw_value = value

            # Resolve enum symbol name for integer value if enum/symbols defined
            if (is_enum or (symbols and not is_bitfield)) and isinstance(value, int):
                sym_list = symbols or []
                sym_by_val = {}
                for s in sym_list:
                    s_v = s.get("value") if isinstance(s, dict) else getattr(s, "value", None)
                    s_n = s.get("name") if isinstance(s, dict) else getattr(s, "name", None)
                    if s_v is not None and s_n:
                        sym_by_val[s_v] = s_n
                if value in sym_by_val:
                    value = sym_by_val[value]
                else:
                    non_zero = [v for v in sym_by_val.keys() if v != 0]
                    if non_zero and all(v % 16 == 0 for v in non_zero):
                        base_v = value & ~0x000F
                        if base_v in sym_by_val:
                            if substate is None:
                                substate = value & 0x000F
                            value = sym_by_val[base_v]
            value, suppress = self._process_counter_monotonicity(
                dev, key, name, existing, value, units, ha_hint
            )
            if suppress and existing is not None:
                return existing

            changed = existing is None or existing.value != value
            field_obj = self._build_field(
                dev, key, existing,
                name=name, label=label, description=description, value=value, raw_value=raw_value,
                units=units, source=source, access=access, symbols=symbols, point_type=point_type,
                is_enum=is_enum, is_bitfield=is_bitfield, bitmask_flags=bitmask_flags,
                is_scale_factor=is_scale_factor, scale_factor_point=scale_factor_point,
                offset=offset, size=size, ha_hint=ha_hint,
                model_id=model_id, model_name=model_name, model_label=model_label,
                mqtt_eq=mqtt_eq, c_key=c_key, substate=substate,
                group_name=group_name, group_index=group_index,
                group_path=group_path, group_label=group_label,
            )
            dev.fields[key] = field_obj

            if value is not None or raw_value is not None:
                dev.last_seen = time.time()
            listeners = list(self._listeners) if changed else []
            compound_listeners = list(self._compound_listeners) if (changed and not group_path) else []

        # Check if this field affects any compound view
        affected_view = None
        if changed and compound_listeners:
            reg = MappingRegistry.get_instance()
            is_mqtt_field = (source == FieldSource.MQTT_PUSH or sub_group == "live" or bool(reg.get_by_mqtt(key)))
            mapping = reg.get_by_mqtt(key) or reg.find_mapping_for_modbus(key)
            if mapping:
                target_comp_sn = device_sn if mapping.device_type == dev.device_type else None
                affected_view = self.get_compound_view(mapping.id, device_sn=target_comp_sn)
                # If this field update came from Modbus, but MQTT is selected for this grouped entity,
                # ignore all Modbus updates for this grouped entity (do not notify compound listeners)
                if (
                    affected_view
                    and not is_mqtt_field
                    and affected_view.latest_source == FieldSource.MQTT_PUSH.value
                ):
                    affected_view = None

        # Notify outside lock
        for listener in listeners:
            try:
                listener(field_obj)
            except Exception as e:
                logger.warning("Error in state change listener: %s", e)

        if affected_view and compound_listeners:
            for c_listener in compound_listeners:
                try:
                    c_listener(affected_view)
                except Exception as e:
                    logger.warning("Error in compound change listener: %s", e)

        return field_obj

    def ensure_field_definition(self, device_sn: str, field_key: str) -> Optional[StateField]:
        """Ensure a StateField metadata definition exists for a device (resolving from catalog if not yet polled)."""
        if not field_key or "*" in field_key:
            return None

        dev = self.devices.get(device_sn)
        if not dev:
            return None

        if field_key in dev.fields:
            return dev.fields[field_key]

        parts = field_key.split(".")
        if len(parts) < 2:
            return None

        dev_type = parts[0]
        if dev_type != dev.device_type:
            return None

        sub_group = parts[1] if len(parts) >= 3 else ""
        group_path = ".".join(parts[2:-1]) if (len(parts) >= 4 and sub_group not in ("live", "compound")) else None
        name = parts[-1]

        # Compound fields are handled separately by get_compound_views()
        if sub_group == "compound":
            return None

        group_name: Optional[str] = None
        group_index: Optional[int] = None
        group_label: Optional[str] = None
        if group_path:
            gp_segs = [s for s in group_path.split(".") if s]
            if len(gp_segs) >= 2 and gp_segs[-1].isdigit():
                group_index = int(gp_segs[-1])
                group_name = gp_segs[-2]
            elif gp_segs:
                group_name = gp_segs[-1]

        label = name
        description = ""
        units = None
        access = "R"
        point_type = "uint16"
        is_enum = False
        is_bitfield = False
        symbols = None
        ha_hint = None
        model_id = None
        model_name = sub_group
        model_label = sub_group

        source = FieldSource.MODBUS_POLL
        scale_factor_point = None
        offset = None
        size = 1
        is_scale_factor = False
        if sub_group == "live":
            model_name = "live"
            model_label = "Push Telemetry"
            source = FieldSource.MQTT_PUSH
            spec = _MQTT_LIVE_SPECS.get((dev_type, name))
            if spec:
                label, description, units, base_hint = spec
                opts = list(base_hint.options) if base_hint and base_hint.options else None
                if not opts and name == "system_mode":
                    from .mqtt import SYSTEM_MODE_NAMES
                    opts = sorted(list(set(SYSTEM_MODE_NAMES.values()))) if SYSTEM_MODE_NAMES else None
                elif not opts and name == "inverter_state_name":
                    from .mqtt import INVERTER_STATE_NAMES
                    opts = sorted(list(set(INVERTER_STATE_NAMES.values()))) if INVERTER_STATE_NAMES else None
                ha_hint = HomeAssistantHint(
                    platform=base_hint.platform if base_hint else "sensor",
                    device_class=base_hint.device_class if base_hint else None,
                    state_class=base_hint.state_class if base_hint else None,
                    unit_of_measurement=units if units is not None else (base_hint.unit_of_measurement if base_hint else None),
                    entity_category=base_hint.entity_category if base_hint else None,
                    options=opts,
                )
            else:
                label = name.replace("_", " ").title()
                if name == "system_mode":
                    from .mqtt import SYSTEM_MODE_NAMES
                    sys_opts = sorted(list(set(SYSTEM_MODE_NAMES.values()))) if SYSTEM_MODE_NAMES else None
                    ha_hint = HomeAssistantHint(platform="sensor", device_class="enum" if sys_opts else None, options=sys_opts)
                elif name == "inverter_state_name":
                    from .mqtt import INVERTER_STATE_NAMES
                    inv_opts = sorted(list(set(INVERTER_STATE_NAMES.values()))) if INVERTER_STATE_NAMES else None
                    ha_hint = HomeAssistantHint(platform="sensor", device_class="enum" if inv_opts else None, options=inv_opts, entity_category="diagnostic")
                elif "state" in name or "status" in name:
                    ha_hint = HomeAssistantHint(platform="sensor", entity_category="diagnostic")
                else:
                    d_class, s_class = infer_ha_classes(units=units, name=name, platform="sensor")
                    if not units:
                        if d_class == "energy":
                            units = "Wh"
                        elif d_class == "power":
                            units = "W"
                        elif d_class == "voltage":
                            units = "V"
                        elif d_class == "current":
                            units = "A"
                        elif d_class == "frequency":
                            units = "Hz"
                        elif d_class == "temperature":
                            units = "°C"
                        elif d_class == "battery":
                            units = "%"

                    if d_class or s_class:
                        ha_hint = HomeAssistantHint(
                            platform="sensor",
                            device_class=d_class,
                            state_class=s_class,
                            unit_of_measurement=units,
                        )
        elif self.catalog:
            cat_model = self.catalog.get_model_by_name(sub_group)
            if not cat_model and sub_group.startswith("model_"):
                try:
                    cat_model = self.catalog.get_model(int(sub_group[6:]))
                except ValueError:
                    pass
            if cat_model:
                model_id = cat_model.model_id
                model_name = cat_model.name
                model_label = cat_model.label
                cat_point = cat_model.get_group_point(group_path, name) if group_path else cat_model.points.get(name)
                if group_path:
                    cat_grp_path = strip_group_indices(group_path)
                    grp_def = cat_model.groups.get(cat_grp_path)
                    group_label = format_group_label(group_path, grp_def.label if grp_def else None, model_id=model_id)
                if cat_point:
                    base_label = cat_point.label or name
                    label = format_group_field_label(group_label, base_label) if group_label else base_label
                    description = cat_point.desc or ""
                    units = cat_point.units
                    access = cat_point.access or "R"
                    point_type = cat_point.type or "uint16"
                    is_enum = cat_point.is_enum
                    is_bitfield = cat_point.is_bitfield
                    symbols = cat_point.symbols
                    is_scale_factor = cat_point.is_scale_factor
                    scale_factor_point = cat_point.sf
                    offset = cat_point.offset
                    if group_path and cat_point.within_group_offset is not None:
                        cat_grp_path = strip_group_indices(group_path)
                        grp_def = cat_model.groups.get(cat_grp_path)
                        if grp_def:
                            inst_idx = group_index if (group_index and group_index >= 1) else 1
                            offset = grp_def.base_offset + (inst_idx - 1) * grp_def.size + cat_point.within_group_offset
                    size = cat_point.size
                    sf_val = None
                    if cat_point.sf:
                        sf_candidates = []
                        if group_path:
                            sf_candidates.append(f"{dev_type}.{sub_group}.{group_path}.{cat_point.sf}")
                            if model_name and model_name != sub_group:
                                sf_candidates.append(f"{dev_type}.{model_name}.{group_path}.{cat_point.sf}")
                        sf_candidates.append(f"{dev_type}.{sub_group}.{cat_point.sf}")
                        if model_name and model_name != sub_group:
                            sf_candidates.append(f"{dev_type}.{model_name}.{cat_point.sf}")
                        for sf_cand_key in sf_candidates:
                            sf_f = dev.fields.get(sf_cand_key)
                            if sf_f is not None and isinstance(sf_f.value, (int, float)) and not isinstance(sf_f.value, bool):
                                sf_val = int(sf_f.value)
                                break
                        if sf_val is None and model_id is not None:
                            for f_existing in dev.fields.values():
                                if (
                                    f_existing.model_id == model_id
                                    and f_existing.name == cat_point.sf
                                    and isinstance(f_existing.value, (int, float))
                                    and not isinstance(f_existing.value, bool)
                                ):
                                    sf_val = int(f_existing.value)
                                    break
                    ha_hint = self.catalog.derive_ha_metadata(cat_point, model_id, sf_value=sf_val)
                    if group_path and ha_hint and not cat_point.is_writable and not ha_hint.entity_category:
                        ha_hint.entity_category = "diagnostic"
                else:
                    logger.debug(
                        "ensure_field_definition: point '%s' not found in catalog model %s (%s) for '%s'",
                        name,
                        cat_model.model_id,
                        cat_model.name,
                        field_key,
                    )
            else:
                logger.debug(
                    "ensure_field_definition: catalog model '%s' not found for '%s' on %s",
                    sub_group,
                    field_key,
                    device_sn,
                )

        logger.debug(
            "Pre-populated field definition '%s' on device %s (source=%s, model_id=%s, units=%s)",
            field_key,
            device_sn,
            source.value,
            model_id,
            units,
        )
        return self.set_field(
            device_sn=device_sn,
            name=name,
            label=label,
            description=description,
            value=None,
            raw_value=None,
            units=units,
            access=access,
            point_type=point_type,
            is_enum=is_enum,
            is_bitfield=is_bitfield,
            symbols=symbols,
            is_scale_factor=is_scale_factor,
            scale_factor_point=scale_factor_point,
            offset=offset,
            size=size,
            ha_hint=ha_hint,
            sub_group=sub_group,
            model_id=model_id,
            model_name=model_name,
            model_label=model_label,
            source=source,
            group_name=group_name,
            group_index=group_index,
            group_path=group_path,
            group_label=group_label,
        )

    def update_from_telemetry_snapshot(self, snapshot: LiveTelemetrySnapshot):
        """Ingest a push telemetry snapshot from internal MQTT using declarative field tables."""
        devs = {"inv": self.get_inverter(), "bat": self.get_battery(), "beacon": self.get_beacon()}

        def emit(devkey, name, label, desc, value, raw, units, hint):
            dev = devs[devkey]
            self.set_field(
                device_sn=dev.serial_number,
                name=name,
                label=label,
                description=desc,
                value=value,
                raw_value=raw,
                units=units,
                source=FieldSource.MQTT_PUSH,
                ha_hint=hint,
                sub_group="live",
            )

        for devkey, name, label, desc, attr, units, hint, cond, conv in _SNAPSHOT_FIELD_SPECS:
            if not devs[devkey]:
                continue
            raw = getattr(snapshot, attr)
            if not _TELEMETRY_CONDITIONS[cond](raw):
                continue
            raw_attr = _SNAPSHOT_RAW_ATTR.get(attr, attr)
            emit(devkey, name, label, desc, conv(raw), getattr(snapshot, raw_attr), units, hint)

        # Ingest channel-level energy and voltage telemetries
        for ch in snapshot.channels.values():
            for names, ch_type, specs in _CHANNEL_FIELD_SPECS:
                primary_dev = specs[0][0]
                if not (ch.channel_type_name in names or ch.channel_type == ch_type) or not devs[primary_dev]:
                    continue
                for devkey, name, label, desc, attr, units, hint, cond, conv in specs:
                    if not devs[devkey]:
                        continue
                    raw = getattr(ch, attr)
                    if not _TELEMETRY_CONDITIONS[cond](raw):
                        continue
                    emit(devkey, name, label, desc, conv(raw), raw, units, hint)
                break

    def update_from_modbus_points(
        self,
        serial_number: str,
        model_id: int,
        raw_values: Dict[str, Any],
        computed_values: Optional[Dict[str, Any]] = None,
        instance_index: int = 0,
        groups_data: Optional[List[Dict[str, Any]]] = None,
        include_bulk_tables: bool = False,
    ):
        """Update fields from a polled SunSpec Modbus model block and optional sub-groups.

        Accurately resolves SunSpec scale factors once, avoiding duplicate multiplier issues.
        """
        model_def = self.catalog.get_model(model_id)
        base_model_name = model_def.name if model_def else f"model_{model_id}"
        base_model_label = model_def.label if (model_def and model_def.label) else base_model_name
        model_name = f"{base_model_name}_{instance_index}" if instance_index > 0 else base_model_name
        model_label = f"{base_model_label} (#{instance_index})" if instance_index > 0 else base_model_label

        def _collect_sfs(block_raw: Dict[str, Any], grp_path: Optional[str] = None) -> Dict[str, int]:
            """Collect valid SunSpec scale factor point values (in [-10, 10], non-sentinel)."""
            sfs: Dict[str, int] = {}
            for pt_name, val in block_raw.items():
                if not model_def:
                    pt_d = None
                elif grp_path:
                    pt_d = model_def.get_group_point(grp_path, pt_name)
                else:
                    pt_d = model_def.points.get(pt_name)
                is_sf_point = is_scale_factor_point(
                    name=pt_name,
                    point_type=pt_d.type if pt_d else None,
                    label=pt_d.label if pt_d else None,
                    explicit=bool(pt_d and pt_d.is_scale_factor),
                )
                if is_sf_point and isinstance(val, (int, float)):
                    if not is_sunspec_sentinel(val, "sunssf") and -10 <= val <= 10:
                        int_val = int(val)
                        sfs[pt_name] = int_val
                        sfs[pt_name.lower()] = int_val
                        sfs[pt_name.upper()] = int_val
            return sfs

        def _ingest_block(
            block_raw: Dict[str, Any],
            block_computed: Optional[Dict[str, Any]],
            block_sfs: Dict[str, int],
            group_name: Optional[str] = None,
            group_index: Optional[int] = None,
            group_path: Optional[str] = None,
            group_label: Optional[str] = None,
        ):
            grp_def = None
            if model_def and group_path:
                grp_def = model_def.groups.get(strip_group_indices(group_path))

            for pt_name, raw_val in block_raw.items():
                if not model_def:
                    pt_def = None
                elif group_path:
                    pt_def = model_def.get_group_point(group_path, pt_name)
                else:
                    pt_def = model_def.points.get(pt_name)

                # Top-level fixed blocks skip header points ID/L/Pad; subgroups only skip Pad
                if group_path:
                    if pt_name == "Pad" or pt_name.startswith("Pad") or (pt_def and pt_def.type == "pad"):
                        continue
                else:
                    if pt_name in ("ID", "L", "Pad") or pt_name.startswith("Pad") or (pt_def and pt_def.type == "pad"):
                        continue

                base_label = pt_def.label if pt_def else pt_name
                label = format_group_field_label(group_label, base_label) if group_label else base_label
                desc = pt_def.desc if pt_def else ""
                units = pt_def.units if pt_def else None
                access = pt_def.access if pt_def else "R"
                pt_type = pt_def.type if pt_def else None

                pt_sf = None
                if pt_def and pt_def.sf:
                    sf_name = pt_def.sf
                    pt_sf = block_sfs.get(sf_name) if sf_name in block_sfs else (
                        block_sfs.get(sf_name.lower()) if sf_name.lower() in block_sfs else block_sfs.get(sf_name.upper())
                    )

                # Determine final scaled value:
                # Case 1: Sentinel value or None represents an unimplemented register (checked at raw level by point type)
                if raw_val is None or is_sunspec_sentinel(raw_val, pt_type):
                    raw_val = None
                    scaled_val = None
                # Case 2: Pre-computed value provided (e.g. from safe_point_cvalue or MockPointValue.scaled_value)
                elif block_computed is not None and pt_name in block_computed:
                    cand = block_computed[pt_name]
                    if cand is not None and isinstance(cand, (int, float)):
                        if math.isnan(cand) or math.isinf(cand) or abs(cand) > 1e12:
                            scaled_val = None
                            raw_val = None
                        else:
                            scaled_val = cand
                    else:
                        scaled_val = cand
                        if cand is None:
                            raw_val = None
                elif group_path and pt_sf is not None and isinstance(raw_val, (int, float)) and not (pt_def and (pt_def.is_enum or pt_def.is_bitfield)):
                    val_scaled = raw_val * (10 ** pt_sf)
                    scaled_val = round(val_scaled, abs(pt_sf)) if pt_sf < 0 else val_scaled
                else:
                    scaled_val = raw_val

                # If enum, lookup against enum symbols:
                # scaled_val becomes the enum symbol name, while raw_val remains the integer register value
                is_sentinel = raw_val is None or is_sunspec_sentinel(raw_val, pt_type)
                substate = None
                if pt_def and pt_def.is_enum and not is_sentinel:
                    lookup_val = raw_val if raw_val is not None else scaled_val
                    sym = pt_def.lookup_symbol(lookup_val)
                    if sym is not None:
                        scaled_val = sym.name
                    if pt_def.has_substate_encoding:
                        substate = pt_def.get_substate(lookup_val)

                # If bitfield, decode integer bitmask into list of active symbol names:
                # scaled_val becomes the list of active flag names, while raw_val remains the integer register value
                bitmask_flags = None
                if pt_def and pt_def.is_bitfield and not is_sentinel:
                    bit_val = raw_val if isinstance(raw_val, int) else (
                        int(raw_val) if isinstance(raw_val, str) and (raw_val.isdigit() or (raw_val.startswith("-") and raw_val[1:].isdigit())) else None
                    )
                    if bit_val is not None:
                        bitmask_flags = pt_def.decode_bitfield(bit_val)
                        scaled_val = bitmask_flags
                    elif isinstance(scaled_val, list):
                        bitmask_flags = scaled_val

                ha_hint = self.catalog.derive_ha_metadata(pt_def, model_id=model_id, sf_value=pt_sf) if pt_def else None
                if group_path and ha_hint and pt_def and not pt_def.is_writable and not ha_hint.entity_category:
                    ha_hint.entity_category = "diagnostic"

                # Symbol definitions if enum or bitfield
                symbols_defs = [s.to_dict() for s in pt_def.symbols] if (pt_def and (pt_def.is_enum or pt_def.is_bitfield or pt_def.symbols)) else None

                # Detect scale factor point
                is_sf = is_scale_factor_point(
                    name=pt_name,
                    point_type=pt_def.type if pt_def else None,
                    label=base_label,
                    explicit=bool(pt_def and pt_def.is_scale_factor),
                )

                pt_offset = pt_def.offset if pt_def else None
                if group_path and pt_def and pt_def.within_group_offset is not None and grp_def:
                    inst_num = group_index if (group_index and group_index >= 1) else 1
                    pt_offset = grp_def.base_offset + (inst_num - 1) * grp_def.size + pt_def.within_group_offset

                self.set_field(
                    device_sn=serial_number,
                    name=pt_name,
                    label=label,
                    description=desc,
                    value=scaled_val,
                    raw_value=raw_val,
                    units=units,
                    source=FieldSource.MODBUS_POLL,
                    access=access,
                    symbols=symbols_defs,
                    point_type=pt_def.type if pt_def else None,
                    is_enum=pt_def.is_enum if pt_def else False,
                    is_bitfield=pt_def.is_bitfield if pt_def else False,
                    bitmask_flags=bitmask_flags,
                    is_scale_factor=is_sf,
                    scale_factor_point=pt_def.sf if pt_def else None,
                    substate=substate,
                    offset=pt_offset,
                    size=pt_def.size if pt_def else 1,
                    ha_hint=ha_hint,
                    sub_group=model_name,
                    model_id=model_id,
                    model_name=model_name,
                    model_label=model_label,
                    group_name=group_name,
                    group_index=group_index,
                    group_path=group_path,
                    group_label=group_label,
                )

        # Ingest fixed-block points first
        scale_factors = _collect_sfs(raw_values)
        _ingest_block(raw_values, computed_values, scale_factors)

        # Ingest permitted sub-group instances (merging parent + group-local scale factors)
        for grp in (groups_data or []):
            g_name = grp.get("group_name") or ""
            g_path = grp.get("group_path")
            if not g_path:
                continue
            if not should_ingest_model_groups(model_id, g_name, include_bulk_tables=include_bulk_tables):
                continue
            g_raw = grp.get("raw_values") or {}
            g_comp = grp.get("computed_values")
            g_index = grp.get("group_index")
            grp_def = model_def.groups.get(strip_group_indices(g_path)) if model_def else None
            g_label = grp.get("group_label") or format_group_label(
                g_path,
                grp_def.label if grp_def else None,
                model_id=model_id,
            )
            g_sfs = dict(scale_factors)
            g_sfs.update(_collect_sfs(g_raw, grp_path=g_path))
            _ingest_block(
                g_raw,
                g_comp,
                g_sfs,
                group_name=g_name or None,
                group_index=g_index,
                group_path=g_path,
                group_label=g_label,
            )

    def subscribe(self, listener: Callable[[StateField], None]):
        """Register a callback for field value changes."""
        with self._lock:
            self._listeners.append(listener)

    def unsubscribe(self, listener: Callable[[StateField], None]):
        """Unregister a callback for field value changes."""
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def get_field_modbus_details(self, device_sn: str, field_key: str) -> Optional[Dict[str, Any]]:
        """Retrieve comprehensive Modbus register details, scale factor definitions, and associated registers."""
        with self._lock:
            dev = self.devices.get(device_sn)
            if not dev:
                clean_sn = device_sn.strip().upper()
                for d in self.devices.values():
                    if d.serial_number.strip().upper() == clean_sn:
                        dev = d
                        break
            if not dev:
                return None

            # Check if requested key is a compound view
            c_view = None
            for cv in self.get_compound_views(dev.serial_number):
                if cv.key == field_key or cv.mapping_id == field_key:
                    c_view = cv
                    break

            underlying_mb_field = None
            if c_view:
                if c_view.modbus_key and c_view.modbus_key in dev.fields:
                    underlying_mb_field = dev.fields[c_view.modbus_key]
                else:
                    for cand in c_view.modbus_candidates:
                        if cand in dev.fields:
                            underlying_mb_field = dev.fields[cand]
                            break
                    if not underlying_mb_field and c_view.modbus_key:
                        underlying_mb_field = self.ensure_field_definition(dev.serial_number, c_view.modbus_key)

            target_field = underlying_mb_field if c_view else dev.fields.get(field_key)
            if not target_field and not c_view:
                # Check if requested key is a unified concept
                for ug in self.get_unified_fields(dev.serial_number):
                    if ug.id == field_key or ug.concept_key == field_key:
                        active_src = next((s for s in ug.sources if s.field_key == ug.active_source_key), None)
                        if not active_src:
                            active_src = next((s for s in ug.sources if s.model_id is not None), None)
                        if active_src:
                            target_field = dev.fields.get(active_src.field_key) or self.ensure_field_definition(dev.serial_number, active_src.field_key)
                            if target_field:
                                break
            if not target_field:
                target_field = self.ensure_field_definition(dev.serial_number, field_key)

            if not target_field and not c_view:
                return None

            # Point and model definition from catalog
            pt_def = None
            model_def = None
            target_gp = getattr(target_field, "group_path", None) if target_field else None
            if target_field:
                if target_field.model_id:
                    model_def = self.catalog.get_model(target_field.model_id)
                    if model_def:
                        pt_def = (
                            model_def.get_group_point(target_gp, target_field.name)
                            if target_gp
                            else model_def.points.get(target_field.name)
                        )
                if not pt_def:
                    pt_def = self.catalog.get_point_for_field(target_field.key)
                    if pt_def and not model_def:
                        for m in self.catalog.models.values():
                            if (target_gp and m.get_group_point(target_gp, target_field.name)) or target_field.name in m.points:
                                model_def = m
                                break

            # If target_field lacks offset or size, sync from pt_def
            if target_field and pt_def:
                if target_field.offset is None:
                    if target_gp and pt_def.within_group_offset is not None and model_def:
                        grp_def = model_def.groups.get(strip_group_indices(target_gp))
                        if grp_def:
                            inst_num = target_field.group_index if (target_field.group_index and target_field.group_index >= 1) else 1
                            target_field.offset = grp_def.base_offset + (inst_num - 1) * grp_def.size + pt_def.within_group_offset
                    elif pt_def.offset is not None:
                        target_field.offset = pt_def.offset
                if target_field.scale_factor_point is None and pt_def.sf:
                    target_field.scale_factor_point = pt_def.sf
                if target_field.size == 1 and pt_def.size != 1:
                    target_field.size = pt_def.size

            # Scale factor info
            sf_info = None
            sf_name = pt_def.sf if pt_def else (target_field.scale_factor_point if target_field else None)
            target_model_name = (target_field.model_name if (target_field and target_field.model_name) else (model_def.name if model_def else ""))
            if sf_name and model_def:
                sf_pt_def = model_def.get_group_point(target_gp, sf_name) if target_gp else model_def.points.get(sf_name)
                if not sf_pt_def:
                    sf_pt_def = model_def.points.get(sf_name)
                sf_m_slug = target_model_name or model_def.name
                sf_key = (
                    f"{dev.device_type}.{sf_m_slug}.{target_gp}.{sf_name}"
                    if (target_gp and sf_pt_def and sf_pt_def.group_path)
                    else f"{dev.device_type}.{sf_m_slug}.{sf_name}"
                )
                sf_field = dev.fields.get(sf_key)
                if not sf_field and target_gp:
                    sf_field = (
                        dev.fields.get(f"{dev.device_type}.{sf_m_slug}.{target_gp}.{sf_name}")
                        or dev.fields.get(f"{dev.device_type}.{model_def.name}.{target_gp}.{sf_name}")
                        or dev.fields.get(f"{dev.device_type}.{sf_m_slug}.{sf_name}")
                        or dev.fields.get(f"{dev.device_type}.{model_def.name}.{sf_name}")
                    )
                if not sf_field:
                    for f in dev.fields.values():
                        if f.model_id == model_def.model_id and f.name == sf_name and (not f.group_path or f.group_path == target_gp):
                            sf_field = f
                            break
                if not sf_field:
                    sf_field = self.ensure_field_definition(dev.serial_number, sf_key)

                sf_val = sf_field.value if sf_field else None
                sf_raw = sf_field.raw_value if sf_field else None
                multiplier = None
                formula = None
                if sf_val is not None and isinstance(sf_val, (int, float)) and -10 <= sf_val <= 10:
                    multiplier = 10 ** int(sf_val)
                    if target_field and target_field.raw_value is not None:
                        formula = f"{target_field.raw_value} × 10^({int(sf_val)}) = {target_field.value} {target_field.units or ''}".strip()
                    else:
                        formula = f"Value = Raw × 10^({int(sf_val)})"

                sf_info = {
                    "name": sf_name,
                    "key": sf_field.key if sf_field else sf_key,
                    "label": sf_pt_def.label if sf_pt_def else (sf_field.label if sf_field else sf_name),
                    "description": sf_pt_def.desc if sf_pt_def else (sf_field.description if sf_field else ""),
                    "type": "sunssf",
                    "offset": sf_field.offset if (sf_field and sf_field.offset is not None) else (sf_pt_def.offset if sf_pt_def else None),
                    "size": sf_pt_def.size if sf_pt_def else 1,
                    "value": sf_val,
                    "raw_value": sf_raw,
                    "raw_hex": f"0x{sf_raw & 0xFFFF:04X}" if isinstance(sf_raw, int) else None,
                    "multiplier": multiplier,
                    "formula": formula,
                }

            # Scaled points (if this field is a scale factor, or for the associated scale factor)
            scaled_points = []
            seen_scaled_keys: set[str] = set()
            is_sf = target_field.is_scale_factor if target_field else False
            query_sf_name = target_field.name if is_sf else sf_name
            if query_sf_name and model_def:
                m_slug = target_model_name or model_def.name
                for p_name, p_d in model_def.points.items():
                    if p_d.group_path:
                        continue
                    if p_d.sf == query_sf_name:
                        p_key = f"{dev.device_type}.{m_slug}.{p_name}"
                        pf = dev.fields.get(p_key) or dev.fields.get(f"{dev.device_type}.{model_def.name}.{p_name}")
                        raw_v = pf.raw_value if pf else None
                        raw_h = None
                        if isinstance(raw_v, int):
                            raw_h = f"0x{raw_v & 0xFFFF:04X}" if p_d.size == 1 else f"0x{raw_v & 0xFFFFFFFF:08X}"
                        entry_key = pf.key if pf else p_key
                        seen_scaled_keys.add(entry_key)
                        scaled_points.append({
                            "name": p_name,
                            "key": entry_key,
                            "label": (pf.label if pf else None) or p_d.label or p_name,
                            "description": p_d.desc or (pf.description if pf else ""),
                            "offset": pf.offset if (pf and pf.offset is not None) else p_d.offset,
                            "size": p_d.size,
                            "type": p_d.type,
                            "raw_value": raw_v,
                            "raw_hex": raw_h,
                            "value": pf.value if pf else None,
                            "units": p_d.units or (pf.units if pf else None),
                            "is_writable": p_d.is_writable,
                        })
                for pf in dev.fields.values():
                    if pf.model_id == model_def.model_id and pf.group_path and pf.scale_factor_point == query_sf_name:
                        if target_gp and not is_sf and pf.group_path != target_gp:
                            continue
                        if pf.key in seen_scaled_keys:
                            continue
                        seen_scaled_keys.add(pf.key)
                        gp_d = model_def.get_group_point(pf.group_path, pf.name)
                        raw_v = pf.raw_value
                        raw_h = None
                        if isinstance(raw_v, int):
                            raw_h = f"0x{raw_v & 0xFFFF:04X}" if pf.size == 1 else f"0x{raw_v & 0xFFFFFFFF:08X}"
                        scaled_points.append({
                            "name": pf.name,
                            "key": pf.key,
                            "label": pf.label or (gp_d.label if gp_d else pf.name),
                            "description": pf.description or (gp_d.desc if gp_d else ""),
                            "offset": pf.offset if pf.offset is not None else (gp_d.offset if gp_d else None),
                            "size": pf.size,
                            "type": pf.point_type or (gp_d.type if gp_d else None),
                            "raw_value": raw_v,
                            "raw_hex": raw_h,
                            "value": pf.value,
                            "units": pf.units or (gp_d.units if gp_d else None),
                            "is_writable": gp_d.is_writable if gp_d else pf.is_writable,
                        })

            # Associated registers
            associated_registers = []
            if model_def and target_field:
                assoc_defs = model_def.get_associated_points(target_field.name, group_path=target_gp)
                m_slug = target_model_name or model_def.name
                for item in assoc_defs:
                    p_d = item["point_def"]
                    if target_gp and p_d.group_path:
                        p_key = f"{dev.device_type}.{m_slug}.{target_gp}.{p_d.name}"
                    else:
                        p_key = f"{dev.device_type}.{m_slug}.{p_d.name}"
                    pf = dev.fields.get(p_key) or (
                        dev.fields.get(f"{dev.device_type}.{model_def.name}.{target_gp}.{p_d.name}")
                        if (target_gp and p_d.group_path)
                        else dev.fields.get(f"{dev.device_type}.{model_def.name}.{p_d.name}")
                    )
                    raw_v = pf.raw_value if pf else None
                    raw_h = None
                    if isinstance(raw_v, int):
                        raw_h = f"0x{raw_v & 0xFFFF:04X}" if p_d.size == 1 else f"0x{raw_v & 0xFFFFFFFF:08X}"
                    associated_registers.append({
                        "name": p_d.name,
                        "key": pf.key if pf else p_key,
                        "label": (pf.label if pf else None) or p_d.label or p_d.name,
                        "description": p_d.desc or (pf.description if pf else ""),
                        "relationship": item["relationship"],
                        "offset": pf.offset if (pf and pf.offset is not None) else p_d.offset,
                        "size": p_d.size,
                        "type": p_d.type,
                        "raw_value": raw_v,
                        "raw_hex": raw_h,
                        "value": pf.value if pf else None,
                        "units": p_d.units or (pf.units if pf else None),
                        "is_writable": p_d.is_writable,
                    })

            # Bitfield breakdown
            bitfield_flags = None
            if target_field and target_field.is_bitfield and pt_def and pt_def.symbols:
                raw_int = target_field.raw_value if isinstance(target_field.raw_value, int) else None
                bitfield_flags = []
                for s in sorted(pt_def.symbols, key=lambda x: x.value):
                    is_set = bool(raw_int & (1 << s.value)) if raw_int is not None else False
                    bitfield_flags.append({
                        "bit": s.value,
                        "mask": f"0x{(1 << s.value):04X}",
                        "name": s.name,
                        "label": s.label or s.name,
                        "desc": s.desc or "",
                        "is_set": is_set,
                    })

            # Enum symbols
            enum_symbols = None
            if target_field and target_field.is_enum and pt_def and pt_def.symbols:
                enum_symbols = []
                for s in sorted(pt_def.symbols, key=lambda x: x.value):
                    is_active = (s.name == target_field.value or s.value == target_field.raw_value)
                    enum_symbols.append({
                        "name": s.name,
                        "value": s.value,
                        "label": s.label or s.name,
                        "desc": s.desc or "",
                        "is_active": is_active,
                    })

            # Compound Link
            compound_link = None
            if c_view:
                compound_link = {
                    "is_compound": True,
                    "key": c_view.key,
                    "mapping_id": c_view.mapping_id,
                    "label": c_view.label,
                    "latest_value": c_view.latest_value,
                    "latest_source": c_view.latest_source,
                    "mqtt_value": c_view.mqtt_value,
                    "mqtt_key": c_view.mqtt_key,
                    "modbus_value": c_view.modbus_value,
                    "modbus_key": c_view.modbus_key,
                    "delta": c_view.delta,
                    "match_pct": c_view.match_pct,
                }
            elif target_field and target_field.compound_key:
                matched_cv = self.get_compound_view(target_field.compound_key.split(".")[-1])
                if matched_cv:
                    compound_link = {
                        "is_compound": False,
                        "key": matched_cv.key,
                        "mapping_id": matched_cv.mapping_id,
                        "label": matched_cv.label,
                        "latest_value": matched_cv.latest_value,
                        "latest_source": matched_cv.latest_source,
                        "mqtt_value": matched_cv.mqtt_value,
                        "mqtt_key": matched_cv.mqtt_key,
                        "modbus_value": matched_cv.modbus_value,
                        "modbus_key": matched_cv.modbus_key,
                        "delta": matched_cv.delta,
                        "match_pct": matched_cv.match_pct,
                    }

            sf_val_num = sf_info["value"] if (sf_info and isinstance(sf_info.get("value"), (int, float))) else None
            bounds_info = target_field.get_bounds(sf_val_num) if target_field else (pt_def.get_bounds(sf_val_num) if pt_def else (c_view.get_bounds() if c_view else None))

            return {
                "device": {
                    "serial_number": dev.serial_number,
                    "slave_id": dev.slave_id,
                    "model_name": dev.model_name,
                    "manufacturer": dev.manufacturer,
                    "version": dev.version,
                    "device_type": dev.device_type,
                },
                "field": target_field.to_dict(sf_value=sf_val_num) if target_field else c_view.to_dict(),
                "model": {
                    "model_id": model_def.model_id if model_def else (target_field.model_id if target_field else None),
                    "name": model_def.name if model_def else (target_field.model_name if target_field else None),
                    "label": model_def.label if model_def else (target_field.model_label if target_field else None),
                    "desc": model_def.desc if model_def else "",
                    "total_points": len(model_def.points) if model_def else 0,
                } if (model_def or (target_field and target_field.model_id)) else None,
                "point_def": pt_def.to_dict(sf_value=sf_val_num) if pt_def else None,
                "group": {
                    "name": target_field.group_name,
                    "index": target_field.group_index,
                    "path": target_field.group_path,
                    "label": target_field.group_label,
                } if (target_field and target_field.group_path) else None,
                "bounds": bounds_info,
                "scale_factor": sf_info,
                "scaled_points": scaled_points,
                "associated_registers": associated_registers,
                "bitfield_flags": bitfield_flags,
                "enum_symbols": enum_symbols,
                "compound_link": compound_link,
            }

    def to_dict(self) -> dict:
        """Full serializable dictionary of all devices and fields."""
        with self._lock:
            return {
                sn: {
                    **dev.to_dict(self.catalog),
                    "fields": dev.serialize_fields(),
                }
                for sn, dev in self.devices.items()
            }
