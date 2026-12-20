"""Opt-In Fail-Safe BMS Battery Calibration State Machine.

Replaces manual Home Assistant helpers, timers, ha_state_machine, and multi-trigger
automations with a restart-safe, checksum-verified Python state machine inside the add-on.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import threading
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import data_dir
from .controls import ControlDispatcher
from .safety import is_mutation_blocked
from .state import StateStore

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_CALIBRATION_STATE_FILE = "battery_calibration.json"
MAX_CORRUPT_QUARANTINE_FILES = 3
MAX_HISTORY_ENTRIES = 25
MAX_CYCLE_DURATION_SECONDS = 86400.0  # 24h safety ceiling
MAX_FUTURE_TIMESTAMP_SKEW_SECONDS = 300.0  # 5m clock skew tolerance
DEFAULT_TICK_INTERVAL_SECONDS = 5.0

ALLOWED_DISCHARGE_MODES = ("SELL", "SELF_SUPPLY")
_ISLANDED_STATES = frozenset({
    "ISLANDED",
    "ISLANDED_WITH_ACCPV",
    "ISLANDED_WITHOUT_ACCPV",
    "ISLAND_OVERLOAD",
})

# Parameter bounds: (default, min, max)
_FLOAT_PARAM_SPECS: Dict[str, Tuple[float, float, float]] = {
    "usage_threshold_kwh": (450.0, 10.0, 5000.0),
    "max_interval_days": (90.0, 7.0, 365.0),
    "calibration_current_a": (14.0, 5.0, 35.0),
    "min_module_temp_c": (15.0, 5.0, 40.0),
    "bottom_cutoff_soc": (2.0, 2.0, 15.0),
    "ocv_rest_minutes": (60.0, 15.0, 240.0),
    "top_balance_timeout_minutes": (45.0, 15.0, 180.0),
}

_BATTERY_SNAPSHOT_KEYS = (
    "SoCMin",
    "SoCMax",
    "SoCRsvMin",
    "SoCRsvMax",
    "AChaMax",
    "ADisChaMax",
)
_SAFE_HARDWARE_FLOORS = {
    "SoCMin": 15.0,
    "SoCRsvMin": 15.0,
    "SoCMax": 100.0,
    "SoCRsvMax": 85.0,
    "AChaMax": 15.0,
    "ADisChaMax": 35.0,
}


class CalibrationState(str, Enum):
    IDLE = "IDLE"
    DISCHARGING = "DISCHARGING"
    RESTING = "RESTING"
    RECHARGING = "RECHARGING"
    TOP_BALANCING = "TOP_BALANCING"
    COMPLETING = "COMPLETING"
    ABORTING = "ABORTING"
    OUTAGE_ABORTING = "OUTAGE_ABORTING"


ACTIVE_STATES = frozenset({
    CalibrationState.DISCHARGING.value,
    CalibrationState.RESTING.value,
    CalibrationState.RECHARGING.value,
    CalibrationState.TOP_BALANCING.value,
})
VALID_STATES = frozenset(s.value for s in CalibrationState)


def get_default_calibration_state_path() -> Path:
    return data_dir() / DEFAULT_CALIBRATION_STATE_FILE


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    if not _is_finite_number(val):
        return default
    return round(max(lo, min(hi, float(val))), 2)


def _canonical_checksum(data: Dict[str, Any]) -> str:
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def default_battery_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {k: d for k, (d, _lo, _hi) in _FLOAT_PARAM_SPECS.items()}
    cfg["discharge_mode"] = "SELL"
    cfg["lock_external_writes"] = True
    return cfg


def sanitize_config(raw: Any) -> Dict[str, Any]:
    cfg = default_battery_config()
    if not isinstance(raw, dict):
        return cfg
    for key, (default, lo, hi) in _FLOAT_PARAM_SPECS.items():
        if key in raw:
            cfg[key] = _clamp_float(raw[key], default, lo, hi)
    mode = raw.get("discharge_mode")
    if isinstance(mode, str) and mode.strip().upper() in ALLOWED_DISCHARGE_MODES:
        cfg["discharge_mode"] = mode.strip().upper()
    lock_val = raw.get("lock_external_writes")
    if isinstance(lock_val, bool):
        cfg["lock_external_writes"] = lock_val
    return cfg


def _sanitize_snapshot(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    snap: Dict[str, Any] = {}
    sys_md = raw.get("SysMd")
    if isinstance(sys_md, str) and sys_md.strip():
        mode_u = sys_md.strip().upper()
        if mode_u != "SAFETY_SHUTDOWN":
            snap["SysMd"] = mode_u
    for k in _BATTERY_SNAPSHOT_KEYS:
        v = raw.get(k)
        if _is_finite_number(v):
            fv = float(v)
            if k.startswith("SoC"):
                snap[k] = max(0.0, min(100.0, fv))
            else:
                snap[k] = max(0.0, min(100.0, fv))
    return snap if snap else None


def default_battery_record() -> Dict[str, Any]:
    return {
        "state": CalibrationState.IDLE.value,
        "config": default_battery_config(),
        "started_at": None,
        "phase_started_at": None,
        "rest_deadline": None,
        "snapshot": None,
        "last_health_check": None,
        "baseline_discharged_wh": None,
        "pre_metrics": None,
        "status_detail": "",
        "history": [],
    }


def _sanitize_history(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw[-MAX_HISTORY_ENTRIES:]:
        if isinstance(item, dict) and isinstance(item.get("outcome"), str):
            out.append(dict(item))
    return out


def _sanitize_battery_record(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Sanitize a battery record and return ``(record, issues)``."""
    issues: List[str] = []
    rec = default_battery_record()
    if not isinstance(raw, dict):
        return rec, ["battery record is not an object"]

    rec["config"] = sanitize_config(raw.get("config"))

    raw_state = raw.get("state", CalibrationState.IDLE.value)
    if isinstance(raw_state, str) and raw_state in VALID_STATES:
        rec["state"] = raw_state
    else:
        rec["state"] = "CORRUPT"
        issues.append(f"unrecognized calibration state {raw_state!r}")

    for ts_key in ("started_at", "phase_started_at", "rest_deadline", "last_health_check"):
        val = raw.get(ts_key)
        if val is None:
            rec[ts_key] = None
        elif _is_finite_number(val) and float(val) >= 0:
            rec[ts_key] = float(val)
        else:
            rec[ts_key] = None
            issues.append(f"invalid timestamp {ts_key}={val!r}")

    base_wh = raw.get("baseline_discharged_wh")
    if base_wh is None:
        rec["baseline_discharged_wh"] = None
    elif _is_finite_number(base_wh) and float(base_wh) >= 0:
        rec["baseline_discharged_wh"] = float(base_wh)
    else:
        rec["baseline_discharged_wh"] = None
        issues.append(f"invalid baseline_discharged_wh={base_wh!r}")

    if raw.get("snapshot") is not None:
        snap = _sanitize_snapshot(raw.get("snapshot"))
        rec["snapshot"] = snap
        if snap is None:
            issues.append("corrupt or empty pre-calibration snapshot")

    if isinstance(raw.get("pre_metrics"), dict):
        rec["pre_metrics"] = dict(raw["pre_metrics"])

    detail = raw.get("status_detail")
    if isinstance(detail, str):
        rec["status_detail"] = detail[:500]

    rec["history"] = _sanitize_history(raw.get("history"))
    return rec, issues


class CalibrationStateStore:
    """Checksum-verified, atomic, self-healing JSON store for calibration state."""

    def __init__(self, path: Optional[Path] = None, clock: Optional[Callable[[], float]] = None):
        self._explicit_path = Path(path) if path is not None else None
        self._clock = clock or time.time

    @property
    def path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else get_default_calibration_state_path()

    @property
    def backup_path(self) -> Path:
        p = self.path
        return p.with_name(p.name + ".bak")

    def _validate_envelope(self, raw_text: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
        try:
            doc = json.loads(raw_text)
        except Exception as exc:
            return None, [f"invalid JSON: {exc}"]
        if not isinstance(doc, dict):
            return None, ["root JSON value is not an object"]
        if doc.get("schema_version") != SCHEMA_VERSION:
            return None, [f"unsupported schema_version={doc.get('schema_version')!r}"]
        data = doc.get("data")
        if not isinstance(data, dict):
            return None, ["missing or non-object 'data' field"]
        expected = _canonical_checksum(data)
        if doc.get("checksum") != expected:
            return None, ["SHA-256 checksum mismatch"]
        enabled = data.get("enabled")
        if not isinstance(enabled, bool):
            return None, ["'data.enabled' is not a boolean"]
        batteries = data.get("batteries")
        if not isinstance(batteries, dict):
            return None, ["'data.batteries' is not an object"]

        clean_bats: Dict[str, Dict[str, Any]] = {}
        issues: List[str] = []
        for sn, raw_rec in batteries.items():
            if not isinstance(sn, str) or not sn.strip():
                issues.append(f"invalid battery serial key {sn!r}")
                continue
            clean_sn = sn.strip().upper()
            rec, rec_issues = _sanitize_battery_record(raw_rec)
            clean_bats[clean_sn] = rec
            for iss in rec_issues:
                issues.append(f"{clean_sn}: {iss}")
        return {"enabled": enabled, "batteries": clean_bats}, issues

    def _quarantine(self, target: Path, reason: str) -> None:
        if not target.exists():
            return
        stamp = int(self._clock())
        corrupt_path = target.with_name(f"{target.name}.corrupt.{stamp}")
        counter = 1
        while corrupt_path.exists():
            corrupt_path = target.with_name(f"{target.name}.corrupt.{stamp}.{counter}")
            counter += 1
        try:
            shutil.move(str(target), str(corrupt_path))
            logger.error("Quarantined corrupt calibration state file %s -> %s (%s)", target, corrupt_path, reason)
        except Exception as exc:
            logger.error("Failed quarantining corrupt calibration state file %s: %s", target, exc)
            return

        # Keep at most MAX_CORRUPT_QUARANTINE_FILES
        prefix = f"{target.name}.corrupt."
        try:
            matches = sorted(
                (p for p in target.parent.iterdir() if p.name.startswith(prefix)),
                key=lambda p: p.stat().st_mtime,
            )
            while len(matches) > MAX_CORRUPT_QUARANTINE_FILES:
                old = matches.pop(0)
                old.unlink(missing_ok=True)
        except Exception as exc:
            logger.debug("Could not prune quarantine files: %s", exc)

    def load(self) -> Tuple[Dict[str, Any], List[str], bool]:
        """Load persisted calibration state with self-healing fallback.

        Returns ``(data, issues, recovered)``.
        """
        primary = self.path
        bak = self.backup_path
        all_issues: List[str] = []
        recovered = False

        if primary.exists():
            try:
                raw_text = primary.read_text(encoding="utf-8")
                data, issues = self._validate_envelope(raw_text)
                if data is not None:
                    return data, issues, False
                all_issues.extend(issues)
                self._quarantine(primary, "; ".join(issues))
                recovered = True
            except Exception as exc:
                msg = f"I/O error reading {primary}: {exc}"
                all_issues.append(msg)
                self._quarantine(primary, msg)
                recovered = True

        if bak.exists():
            try:
                bak_text = bak.read_text(encoding="utf-8")
                data, issues = self._validate_envelope(bak_text)
                if data is not None:
                    logger.warning("Recovered calibration state from backup %s", bak)
                    all_issues.append("recovered from .bak backup")
                    all_issues.extend(issues)
                    self.save(data)
                    return data, all_issues, True
                all_issues.extend(f"backup: {i}" for i in issues)
            except Exception as exc:
                all_issues.append(f"backup I/O error: {exc}")

        fresh = {"enabled": False, "batteries": {}}
        if recovered or all_issues:
            logger.warning(
                "Initializing clean default calibration state after recovery (%s)",
                "; ".join(all_issues),
            )
            self.save(fresh)
        return fresh, all_issues, recovered

    def save(self, data: Dict[str, Any]) -> None:
        """Atomically persist calibration state with fsync and rolling .bak backup."""
        primary = self.path
        bak = self.backup_path
        primary.parent.mkdir(parents=True, exist_ok=True)

        clean_data = {
            "enabled": bool(data.get("enabled", False)),
            "batteries": data.get("batteries", {}),
        }
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": float(self._clock()),
            "checksum": _canonical_checksum(clean_data),
            "data": clean_data,
        }
        encoded = json.dumps(envelope, indent=2, sort_keys=True, ensure_ascii=True)

        tmp_path = primary.with_name(f"{primary.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())

            # Preserve current valid primary file as .bak before replacing
            if primary.exists():
                try:
                    cur_text = primary.read_text(encoding="utf-8")
                    cur_data, _ = self._validate_envelope(cur_text)
                    if cur_data is not None:
                        bak_tmp = bak.with_name(f"{bak.name}.tmp.{os.getpid()}.{threading.get_ident()}")
                        with open(bak_tmp, "w", encoding="utf-8") as bfh:
                            bfh.write(cur_text)
                            bfh.flush()
                            os.fsync(bfh.fileno())
                        os.replace(bak_tmp, bak)
                except Exception as exc:
                    logger.debug("Skipping .bak update: %s", exc)

            os.replace(tmp_path, primary)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
            raise


class BatteryCalibrationManager:
    """Manages opt-in fail-safe BMS calibration cycles across PWRcell battery cabinets."""

    def __init__(
        self,
        state_store: StateStore,
        controls: ControlDispatcher,
        state_path: Optional[Path] = None,
        clock: Optional[Callable[[], float]] = None,
        tick_interval: float = DEFAULT_TICK_INTERVAL_SECONDS,
    ):
        self.state_store = state_store
        self.controls = controls
        self._store = CalibrationStateStore(path=state_path, clock=clock)
        self._clock = clock or time.time
        self._tick_interval = float(tick_interval)

        self._lock = threading.RLock()
        self._listeners: List[Callable[[str, Dict[str, Any]], None]] = []
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False

        # In-memory debounce timers (reset cleanly on process restart)
        self._bottom_cutoff_since: Dict[str, float] = {}
        self._standby_since: Dict[str, float] = {}
        self._taper_since: Dict[str, float] = {}

        loaded, issues, recovered = self._store.load()
        self._data: Dict[str, Any] = loaded
        self._startup_recovery_issues = issues
        self._recovered_on_load = recovered

    # ── Subscriptions ──────────────────────────────────────────────────────

    def subscribe(self, callback: Callable[[str, Dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def _emit(self, event_type: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(event_type, payload)
            except Exception as exc:
                logger.warning("Calibration listener error on %s: %s", event_type, exc)

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()

        self.recover_active_states()

        self._thread = threading.Thread(
            target=self._tick_loop,
            name="PwrCellCalibration",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread and thread.is_alive():
            thread.join(timeout=2.0)

    def _tick_loop(self) -> None:
        while self._running and not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                logger.error("Error in battery calibration tick loop: %s", exc)
            self._stop_event.wait(self._tick_interval)

    # ── State & Config Accessors ───────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        with self._lock:
            return bool(self._data.get("enabled", False))

    def _norm_sn(self, device_sn: str) -> str:
        return (device_sn or "").strip().upper()

    def _ensure_record(self, device_sn: str) -> Dict[str, Any]:
        sn = self._norm_sn(device_sn)
        bats = self._data.setdefault("batteries", {})
        if sn not in bats:
            bats[sn] = default_battery_record()
        return bats[sn]

    def _persist(self) -> None:
        self._store.save(self._data)

    def get_state(self, device_sn: str) -> str:
        with self._lock:
            rec = self._data.get("batteries", {}).get(self._norm_sn(device_sn))
            if not rec:
                return CalibrationState.IDLE.value
            st = rec.get("state", CalibrationState.IDLE.value)
            return st if st in VALID_STATES else CalibrationState.IDLE.value

    def get_active_serial(self) -> Optional[str]:
        with self._lock:
            for sn, rec in self._data.get("batteries", {}).items():
                if rec.get("state") in ACTIVE_STATES:
                    return sn
        return None

    def set_enabled(self, enabled: bool) -> bool:
        """Toggle opt-in battery calibration feature. Disabling safely aborts active cycles."""
        enabled = bool(enabled)
        if not enabled:
            active_to_abort: List[str] = []
            with self._lock:
                for sn, rec in self._data.get("batteries", {}).items():
                    if rec.get("state") != CalibrationState.IDLE.value:
                        active_to_abort.append(sn)
            for sn in active_to_abort:
                self._recover_or_abort(sn, reason="Calibration feature disabled; safely restored settings")

        with self._lock:
            changed = (bool(self._data.get("enabled", False)) != enabled)
            self._data["enabled"] = enabled
            self._persist()

        if changed:
            logger.info("BMS battery calibration feature %s", "ENABLED" if enabled else "DISABLED")
            self._emit("enabled_changed", {"enabled": enabled})
        return enabled

    def update_config(self, device_sn: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Update and sanitize per-battery calibration configuration parameters."""
        sn = self._norm_sn(device_sn)
        with self._lock:
            rec = self._ensure_record(sn)
            merged = dict(rec.get("config", default_battery_config()))
            if isinstance(updates, dict):
                merged.update(updates)
            rec["config"] = sanitize_config(merged)
            self._persist()
            new_cfg = dict(rec["config"])
        self._emit("config_changed", {"device_sn": sn, "config": new_cfg})
        return new_cfg

    def is_external_write_locked(self, device_sn: Optional[str], field_key: str) -> bool:
        """Return True if an external MQTT write should be ignored during active calibration."""
        if not self.enabled:
            return False
        fk = (field_key or "").strip()
        fk_lower = fk.lower()
        clean_sn = self._norm_sn(device_sn or "")

        with self._lock:
            for bat_sn, rec in self._data.get("batteries", {}).items():
                if rec.get("state") not in ACTIVE_STATES:
                    continue
                if not rec.get("config", {}).get("lock_external_writes", True):
                    continue
                # Lock system-wide operating mode writes on any device while calibrating
                if (
                    fk_lower.endswith(".sysmd")
                    or fk_lower.endswith(".system_mode")
                    or fk_lower in ("system_mode", "inverter.live.system_mode", "inverter.compound.system_mode")
                ):
                    return True
                # Lock control writes targeting the calibrating battery cabinet
                if clean_sn == bat_sn and any(
                    k in fk_lower for k in ("socmin", "socmax", "socrsvmin", "socrsvmax", "achamax", "adischamax")
                ):
                    return True
        return False

    # ── Telemetry Reading Helpers ──────────────────────────────────────────

    def _get_field_value(self, device_sn: str, *keys: str) -> Any:
        dev = self.state_store.get_device(device_sn)
        if not dev:
            return None
        for k in keys:
            f = dev.fields.get(k)
            if f is not None and f.value is not None:
                return f.value
        return None

    def _get_live_snapshot_metrics(self, device_sn: str) -> Dict[str, Any]:
        bat = self.state_store.get_device(device_sn)
        inv = self.state_store.get_inverter()
        beacon = self.state_store.get_beacon()

        inv_state = None
        sys_mode = None
        if inv:
            try:
                cv_st = self.state_store.get_compound_view("inverter_state", device_sn=inv.serial_number)
                inv_state = cv_st.latest_value if cv_st else None
            except Exception:
                inv_state = None
            if inv_state is None:
                inv_state = self._get_field_value(
                    inv.serial_number, "inverter.live.inverter_state_name", "inverter.REbus_status.St"
                )
            try:
                cv_md = self.state_store.get_compound_view("system_mode", device_sn=inv.serial_number)
                sys_mode = cv_md.latest_value if cv_md else None
            except Exception:
                sys_mode = None
            if sys_mode is None:
                sys_mode = self._get_field_value(
                    inv.serial_number, "inverter.live.system_mode", "inverter.inverter_status.SysMd"
                )
        if not sys_mode and beacon:
            sys_mode = self._get_field_value(beacon.serial_number, "rebus_beacon.REbus_dir.SysMd")

        soc = None
        soh = None
        power_w = None
        discharged_wh = None
        batt_state = None
        bank_state = None
        min_mod_temp_c = None
        cell_skew_mv = None
        effective_kwh = None
        if bat:
            try:
                cv_soc = self.state_store.get_compound_view("battery_soc", device_sn=bat.serial_number)
                soc = float(cv_soc.latest_value) if (cv_soc and _is_finite_number(cv_soc.latest_value)) else None
            except Exception:
                soc = None
            if soc is None:
                v = self._get_field_value(bat.serial_number, "battery.live.state_of_charge", "battery.battery.SoC")
                soc = float(v) if _is_finite_number(v) else None

            try:
                cv_soh = self.state_store.get_compound_view("battery_soh", device_sn=bat.serial_number)
                soh = float(cv_soh.latest_value) if (cv_soh and _is_finite_number(cv_soh.latest_value)) else None
            except Exception:
                soh = None
            if soh is None:
                v = self._get_field_value(bat.serial_number, "battery.live.state_of_health", "battery.battery.SoH")
                soh = float(v) if _is_finite_number(v) else None

            try:
                cv_pwr = self.state_store.get_compound_view("battery_power", device_sn=bat.serial_number)
                power_w = float(cv_pwr.latest_value) if (cv_pwr and _is_finite_number(cv_pwr.latest_value)) else None
            except Exception:
                power_w = None
            if power_w is None:
                v = self._get_field_value(bat.serial_number, "battery.live.battery_power_w", "battery.DCB105_warranty.W")
                power_w = float(v) if _is_finite_number(v) else None

            try:
                cv_dis = self.state_store.get_compound_view("battery_exported_energy", device_sn=bat.serial_number)
                discharged_wh = float(cv_dis.latest_value) if (cv_dis and _is_finite_number(cv_dis.latest_value)) else None
            except Exception:
                discharged_wh = None
            if discharged_wh is None:
                v = self._get_field_value(bat.serial_number, "battery.live.storage_discharged_energy_wh")
                discharged_wh = float(v) if _is_finite_number(v) else None

            batt_state = self._get_field_value(bat.serial_number, "battery.battery.State")
            bank_state = self._get_field_value(bat.serial_number, "battery.REbus_status.St")

            t_val = self._get_field_value(bat.serial_number, "battery.lithium_ion_string.ModTmpMin")
            if _is_finite_number(t_val):
                min_mod_temp_c = float(t_val)
            else:
                mod_temps = [
                    float(f.value)
                    for k, f in list(bat.fields.items())
                    if k.endswith(".ModCellTmpMin") and _is_finite_number(f.value)
                ]
                if not mod_temps:
                    mod_temps = [
                        float(f.value)
                        for k, f in list(bat.fields.items())
                        if k.endswith(".ModCellTmpAvg") and _is_finite_number(f.value)
                    ]
                if mod_temps:
                    min_mod_temp_c = min(mod_temps)

            sk = self._get_field_value(bat.serial_number, "battery.health.cell_voltage_skew")
            cell_skew_mv = int(round(float(sk))) if _is_finite_number(sk) else None
            ek = self._get_field_value(bat.serial_number, "battery.health.effective_energy_capacity")
            effective_kwh = float(ek) if _is_finite_number(ek) else None

        return {
            "battery_online": bool(bat and bat.online),
            "inverter_state": str(inv_state).strip().upper() if inv_state is not None else None,
            "system_mode": str(sys_mode).strip().upper() if sys_mode is not None else None,
            "soc": soc,
            "soh": soh,
            "power_w": power_w,
            "discharged_wh": discharged_wh,
            "battery_state": str(batt_state).strip().upper() if batt_state is not None else None,
            "bank_state": str(bank_state).strip().upper() if bank_state is not None else None,
            "min_module_temp_c": min_mod_temp_c,
            "cell_voltage_skew_mv": cell_skew_mv,
            "effective_energy_capacity_kwh": effective_kwh,
        }

    def _capture_snapshot(self, device_sn: str) -> Dict[str, Any]:
        metrics = self._get_live_snapshot_metrics(device_sn)
        snap: Dict[str, Any] = {}
        if metrics["system_mode"] and metrics["system_mode"] != "SAFETY_SHUTDOWN":
            snap["SysMd"] = metrics["system_mode"]
        for k in _BATTERY_SNAPSHOT_KEYS:
            v = self._get_field_value(device_sn, f"battery.battery.{k}")
            if _is_finite_number(v):
                snap[k] = float(v)
        return snap

    def _write_battery_point(self, device_sn: str, point_name: str, value: float) -> None:
        field_key = f"battery.battery.{point_name}"
        if is_mutation_blocked(field_key, device_sn=device_sn):
            logger.warning("Skipping blocked calibration write %s on %s", field_key, device_sn)
            return
        dev = self.state_store.get_device(device_sn)
        write_val = float(value)
        if dev and field_key in dev.fields:
            bounds = dev.fields[field_key].get_bounds()
            b_min = bounds.get("min_value")
            b_max = bounds.get("max_value")
            if _is_finite_number(b_min):
                write_val = max(float(b_min), write_val)
            if _is_finite_number(b_max):
                write_val = min(float(b_max), write_val)
        self.controls.write_field(field_key, write_val, device_sn=device_sn)

    def _write_system_mode(self, mode_name: str) -> None:
        if mode_name.upper() == "SAFETY_SHUTDOWN":
            raise ValueError("Calibration will never write SAFETY_SHUTDOWN")
        if is_mutation_blocked("SysMd") or is_mutation_blocked("system_mode"):
            raise PermissionError("System operating mode mutation is blocked by safety configuration")
        self.controls.set_system_mode(mode_name.upper())

    def _restore_snapshot_or_repair(self, device_sn: str, snapshot: Optional[Dict[str, Any]], *, outage: bool = False) -> str:
        """Restore snapshotted setpoints idempotently, or repair stranded calibration overrides."""
        used_repair = False
        if snapshot:
            for k in _BATTERY_SNAPSHOT_KEYS:
                if outage and k in ("SoCMax", "SoCRsvMax"):
                    self._write_battery_point(device_sn, k, 100.0)
                elif k in snapshot and _is_finite_number(snapshot[k]):
                    val = float(snapshot[k])
                    if k in ("SoCMin", "SoCRsvMin") and val < 10.0:
                        val = _SAFE_HARDWARE_FLOORS[k]
                    self._write_battery_point(device_sn, k, val)
            if outage:
                self._write_system_mode("PRIORITY_BACKUP")
            elif snapshot.get("SysMd") and snapshot["SysMd"] != "SAFETY_SHUTDOWN":
                self._write_system_mode(str(snapshot["SysMd"]))
            return "restored_snapshot"

        # Hardware safety repair when snapshot is missing/corrupt
        used_repair = True
        for k in ("SoCMin", "SoCRsvMin"):
            cur = self._get_field_value(device_sn, f"battery.battery.{k}")
            if _is_finite_number(cur) and float(cur) < 10.0:
                self._write_battery_point(device_sn, k, _SAFE_HARDWARE_FLOORS[k])
        cur_chg = self._get_field_value(device_sn, "battery.battery.AChaMax")
        if _is_finite_number(cur_chg) and float(cur_chg) <= 0.0:
            self._write_battery_point(device_sn, "AChaMax", _SAFE_HARDWARE_FLOORS["AChaMax"])
        if outage:
            self._write_battery_point(device_sn, "SoCMax", 100.0)
            self._write_battery_point(device_sn, "SoCRsvMax", 100.0)
            self._write_system_mode("PRIORITY_BACKUP")
        else:
            metrics = self._get_live_snapshot_metrics(device_sn)
            if metrics["system_mode"] == "SELL":
                self._write_system_mode("CLEAN_BACKUP")
        return "hardware_safety_repair" if used_repair else "restored_snapshot"

    # ── Pre-flight & Baseline ──────────────────────────────────────────────

    def _ensure_baseline_anchor(self, device_sn: str, discharged_wh: Optional[float]) -> float:
        """Return non-negative discharged kWh since last calibration, re-anchoring if corrupt/reset."""
        if discharged_wh is None or not _is_finite_number(discharged_wh) or discharged_wh < 0:
            return 0.0
        with self._lock:
            rec = self._ensure_record(device_sn)
            base = rec.get("baseline_discharged_wh")
            if base is None or not _is_finite_number(base) or base < 0 or base > discharged_wh:
                rec["baseline_discharged_wh"] = float(discharged_wh)
                self._persist()
                return 0.0
            return round((float(discharged_wh) - float(base)) / 1000.0, 2)

    def check_preflight(self, device_sn: str) -> Tuple[bool, str]:
        sn = self._norm_sn(device_sn)
        if not self.enabled:
            return False, "Battery calibration is disabled (opt-in via Web Explorer)"
        cur_state = self.get_state(sn)
        if cur_state != CalibrationState.IDLE.value:
            return False, f"Calibration already active ({cur_state})"
        other_active = self.get_active_serial()
        if other_active and other_active != sn:
            return False, f"Another battery ({other_active}) is currently calibrating"

        dev = self.state_store.get_device(sn)
        if not dev or dev.device_type != "battery":
            return False, f"Battery device {sn} not found"
        if not dev.online:
            return False, f"Battery {sn} is offline"

        metrics = self._get_live_snapshot_metrics(sn)
        inv_st = metrics["inverter_state"]
        if inv_st != "GRID_CONNECTED":
            return False, f"Inverter state is {inv_st or 'UNKNOWN'} (must be GRID_CONNECTED)"

        with self._lock:
            rec = self._ensure_record(sn)
            min_temp_c = float(rec["config"]["min_module_temp_c"])

        mod_t = metrics["min_module_temp_c"]
        if mod_t is None:
            return False, "Minimum module temperature is unavailable"
        if mod_t <= min_temp_c:
            return False, f"Min module temp is {mod_t:.1f}°C (must be > {min_temp_c:.1f}°C)"

        return True, "Ready"

    # ── Automated Recovery ─────────────────────────────────────────────────

    def _record_history(
        self,
        rec: Dict[str, Any],
        *,
        outcome: str,
        reason: str,
        now: float,
        post_metrics: Optional[Dict[str, Any]] = None,
    ) -> None:
        entry = {
            "started_at": rec.get("started_at"),
            "ended_at": now,
            "outcome": outcome,
            "reason": reason[:300],
            "pre_metrics": rec.get("pre_metrics"),
            "post_metrics": post_metrics,
        }
        hist = rec.setdefault("history", [])
        hist.append(entry)
        if len(hist) > MAX_HISTORY_ENTRIES:
            del hist[:-MAX_HISTORY_ENTRIES]

    def _recover_or_abort(
        self,
        device_sn: str,
        *,
        reason: str,
        outcome: str = "recovered",
        outage: bool = False,
    ) -> None:
        sn = self._norm_sn(device_sn)
        now = self._clock()
        with self._lock:
            rec = self._ensure_record(sn)
            snapshot = rec.get("snapshot")
            rec["state"] = CalibrationState.OUTAGE_ABORTING.value if outage else CalibrationState.ABORTING.value
            rec["phase_started_at"] = now
            rec["status_detail"] = reason
            self._persist()

        self._emit("state_changed", {"device_sn": sn, "state": rec["state"], "status_detail": reason})

        repair_mode = "skipped_error"
        try:
            repair_mode = self._restore_snapshot_or_repair(sn, snapshot, outage=outage)
        except Exception as exc:
            logger.error("Failed restoring hardware settings for %s during %s: %s", sn, outcome, exc)
            reason = f"{reason} (restore error: {exc})"

        metrics = self._get_live_snapshot_metrics(sn)
        post = {
            "soc": metrics["soc"],
            "soh": metrics["soh"],
            "effective_kwh": metrics["effective_energy_capacity_kwh"],
            "cell_skew_mv": metrics["cell_voltage_skew_mv"],
            "restore_mode": repair_mode,
        }
        with self._lock:
            rec = self._ensure_record(sn)
            self._record_history(rec, outcome=outcome, reason=reason, now=now, post_metrics=post)
            rec["state"] = CalibrationState.IDLE.value
            rec["started_at"] = None
            rec["phase_started_at"] = None
            rec["rest_deadline"] = None
            rec["snapshot"] = None
            rec["pre_metrics"] = None
            rec["status_detail"] = reason
            self._bottom_cutoff_since.pop(sn, None)
            self._standby_since.pop(sn, None)
            self._taper_since.pop(sn, None)
            self._persist()

        logger.warning("Calibration %s for %s: %s (mode=%s)", outcome, sn, reason, repair_mode)
        self._emit("state_changed", {"device_sn": sn, "state": CalibrationState.IDLE.value, "status_detail": reason})

    def recover_active_states(self) -> None:
        """Inspect persisted states and automatically recover any corrupt/stale/disabled active states."""
        now = self._clock()
        with self._lock:
            serials = list(self._data.get("batteries", {}).keys())
            enabled = bool(self._data.get("enabled", False))

        for sn in serials:
            with self._lock:
                rec = self._ensure_record(sn)
                state = rec.get("state", CalibrationState.IDLE.value)
                started_at = rec.get("started_at")
                phase_started_at = rec.get("phase_started_at")
                rest_deadline = rec.get("rest_deadline")
                snapshot = rec.get("snapshot")

            if state == CalibrationState.IDLE.value:
                continue

            if not enabled:
                self._recover_or_abort(sn, reason="Recovered: active state found while calibration disabled", outcome="recovered")
                continue

            if state not in ACTIVE_STATES:
                self._recover_or_abort(sn, reason=f"Recovered from invalid persisted state {state!r}", outcome="recovered")
                continue

            if not snapshot:
                self._recover_or_abort(sn, reason="Recovered: active calibration missing pre-calibration snapshot", outcome="recovered")
                continue

            if started_at is None or started_at > now + MAX_FUTURE_TIMESTAMP_SKEW_SECONDS:
                self._recover_or_abort(sn, reason="Recovered: invalid or future started_at timestamp", outcome="recovered")
                continue

            if phase_started_at is not None and phase_started_at > now + MAX_FUTURE_TIMESTAMP_SKEW_SECONDS:
                self._recover_or_abort(sn, reason="Recovered: future phase_started_at timestamp", outcome="recovered")
                continue

            if (now - started_at) > MAX_CYCLE_DURATION_SECONDS:
                self._recover_or_abort(sn, reason="Recovered: active calibration exceeded 24h safety ceiling", outcome="recovered")
                continue

            if state == CalibrationState.RESTING.value:
                if rest_deadline is None or rest_deadline > now + MAX_CYCLE_DURATION_SECONDS:
                    self._recover_or_abort(sn, reason="Recovered: invalid rest_deadline in RESTING state", outcome="recovered")
                    continue

            # Valid active state within 24h: idempotently re-assert phase setpoints
            logger.info("Resuming valid active calibration state %s for %s", state, sn)
            try:
                self._apply_phase_setpoints(sn, state)
            except Exception as exc:
                logger.warning("Failed re-asserting %s setpoints for %s on resume: %s", state, sn, exc)

    # ── Control Actions ────────────────────────────────────────────────────

    def start_calibration(self, device_sn: str) -> Tuple[bool, str]:
        sn = self._norm_sn(device_sn)
        ok, reason = self.check_preflight(sn)
        if not ok:
            with self._lock:
                rec = self._ensure_record(sn)
                rec["status_detail"] = f"Start blocked: {reason}"
                self._persist()
            self._emit("state_changed", {"device_sn": sn, "state": self.get_state(sn), "status_detail": f"Start blocked: {reason}"})
            return False, reason

        now = self._clock()
        metrics = self._get_live_snapshot_metrics(sn)
        snapshot = self._capture_snapshot(sn)
        pre_metrics = {
            "soc": metrics["soc"],
            "soh": metrics["soh"],
            "effective_kwh": metrics["effective_energy_capacity_kwh"],
            "cell_skew_mv": metrics["cell_voltage_skew_mv"],
            "min_module_temp_c": metrics["min_module_temp_c"],
        }

        with self._lock:
            rec = self._ensure_record(sn)
            rec["snapshot"] = snapshot
            rec["pre_metrics"] = pre_metrics
            rec["started_at"] = now
            rec["phase_started_at"] = now
            rec["rest_deadline"] = None
            rec["state"] = CalibrationState.DISCHARGING.value
            rec["status_detail"] = "Phase 1/4: Discharging to bottom cutoff"
            self._bottom_cutoff_since.pop(sn, None)
            self._standby_since.pop(sn, None)
            self._taper_since.pop(sn, None)
            # Persist snapshot BEFORE writing hardware so crashes are always recoverable
            self._persist()

        try:
            self._apply_phase_setpoints(sn, CalibrationState.DISCHARGING.value)
        except Exception as exc:
            self._recover_or_abort(sn, reason=f"Modbus write failed starting calibration: {exc}", outcome="error")
            return False, f"Modbus write failed: {exc}"

        self._emit("state_changed", {"device_sn": sn, "state": CalibrationState.DISCHARGING.value, "status_detail": rec["status_detail"]})
        return True, "Calibration started"

    def abort_calibration(self, device_sn: str, reason: str = "Manually aborted") -> Tuple[bool, str]:
        sn = self._norm_sn(device_sn)
        cur = self.get_state(sn)
        if cur == CalibrationState.IDLE.value:
            return False, "No active calibration to abort"
        self._recover_or_abort(sn, reason=reason, outcome="aborted", outage=False)
        return True, reason

    def _apply_phase_setpoints(self, device_sn: str, state: str) -> None:
        sn = self._norm_sn(device_sn)
        with self._lock:
            rec = self._ensure_record(sn)
            cfg = dict(rec["config"])
            snap = dict(rec.get("snapshot") or {})

        cal_a = float(cfg["calibration_current_a"])
        cutoff = float(cfg["bottom_cutoff_soc"])
        dis_mode = str(cfg["discharge_mode"])

        if state == CalibrationState.DISCHARGING.value:
            self._write_battery_point(sn, "SoCMin", cutoff)
            self._write_battery_point(sn, "SoCRsvMin", cutoff)
            self._write_battery_point(sn, "ADisChaMax", cal_a)
            self._write_battery_point(sn, "AChaMax", cal_a)
            self._write_system_mode(dis_mode)
        elif state == CalibrationState.RESTING.value:
            self._write_battery_point(sn, "AChaMax", 0.0)
            self._write_system_mode("SELF_SUPPLY")
        elif state in (CalibrationState.RECHARGING.value, CalibrationState.TOP_BALANCING.value):
            restore_soc_min = float(snap["SoCMin"]) if _is_finite_number(snap.get("SoCMin")) else _SAFE_HARDWARE_FLOORS["SoCMin"]
            restore_rsv_min = float(snap["SoCRsvMin"]) if _is_finite_number(snap.get("SoCRsvMin")) else _SAFE_HARDWARE_FLOORS["SoCRsvMin"]
            restore_dis_a = float(snap["ADisChaMax"]) if _is_finite_number(snap.get("ADisChaMax")) else _SAFE_HARDWARE_FLOORS["ADisChaMax"]
            self._write_battery_point(sn, "SoCMax", 100.0)
            self._write_battery_point(sn, "SoCRsvMax", 100.0)
            self._write_battery_point(sn, "SoCRsvMin", max(10.0, restore_rsv_min))
            self._write_battery_point(sn, "SoCMin", max(10.0, restore_soc_min))
            self._write_battery_point(sn, "AChaMax", cal_a)
            self._write_battery_point(sn, "ADisChaMax", restore_dis_a)
            self._write_system_mode("PRIORITY_BACKUP")

    # ── State Machine Tick ─────────────────────────────────────────────────

    def tick(self) -> None:
        now = self._clock()
        with self._lock:
            serials = list(self._data.get("batteries", {}).keys())
            enabled = bool(self._data.get("enabled", False))

        # Keep baseline anchored for every discovered battery
        for dev in self.state_store.get_devices_by_type("battery"):
            metrics = self._get_live_snapshot_metrics(dev.serial_number)
            self._ensure_baseline_anchor(dev.serial_number, metrics["discharged_wh"])

        for sn in serials:
            with self._lock:
                rec = self._ensure_record(sn)
                state = rec.get("state", CalibrationState.IDLE.value)
                cfg = dict(rec["config"])
                started_at = rec.get("started_at")
                phase_started_at = rec.get("phase_started_at")
                rest_deadline = rec.get("rest_deadline")

            if state == CalibrationState.IDLE.value:
                continue

            if not enabled:
                self._recover_or_abort(sn, reason="Disabled during active calibration", outcome="recovered")
                continue

            if state not in ACTIVE_STATES or started_at is None or (now - started_at) > MAX_CYCLE_DURATION_SECONDS:
                self._recover_or_abort(sn, reason="Safety timeout or invalid active state", outcome="recovered")
                continue

            metrics = self._get_live_snapshot_metrics(sn)

            # Immediate grid outage abort from any active phase
            if metrics["inverter_state"] in _ISLANDED_STATES:
                self._recover_or_abort(
                    sn,
                    reason=f"Grid outage detected ({metrics['inverter_state']}); switched to PRIORITY_BACKUP",
                    outcome="outage_aborted",
                    outage=True,
                )
                continue

            soc = metrics["soc"]
            pwr = metrics["power_w"]
            batt_st = metrics["battery_state"]
            bank_st = metrics["bank_state"]

            if state == CalibrationState.DISCHARGING.value:
                at_cutoff = (soc is not None and soc < 5.0) and (
                    bank_st == "DISCONNECTED" or batt_st == "WAITING"
                )
                if at_cutoff:
                    since = self._bottom_cutoff_since.setdefault(sn, now)
                    if (now - since) >= 60.0:
                        self._transition_to_resting(sn, now, cfg)
                else:
                    self._bottom_cutoff_since.pop(sn, None)

            elif state == CalibrationState.RESTING.value:
                if rest_deadline is None:
                    self._recover_or_abort(sn, reason="Missing rest_deadline in RESTING state", outcome="recovered")
                    continue
                if now >= rest_deadline:
                    self._transition_to_recharging(sn, now, cfg)

            elif state == CalibrationState.RECHARGING.value:
                if soc is not None and soc > 99.4:
                    with self._lock:
                        rec = self._ensure_record(sn)
                        rec["state"] = CalibrationState.TOP_BALANCING.value
                        rec["phase_started_at"] = now
                        rec["status_detail"] = "Phase 4/4: Top balancing (>99.4% SoC)"
                        self._persist()
                    self._emit("state_changed", {"device_sn": sn, "state": CalibrationState.TOP_BALANCING.value, "status_detail": rec["status_detail"]})
                elif self._should_complete(sn, now, soc, pwr, batt_st, phase_started_at, cfg, is_top_balance=False):
                    self._complete_calibration(sn, now, metrics)

            elif state == CalibrationState.TOP_BALANCING.value:
                if self._should_complete(sn, now, soc, pwr, batt_st, phase_started_at, cfg, is_top_balance=True):
                    self._complete_calibration(sn, now, metrics)

    def _transition_to_resting(self, sn: str, now: float, cfg: Dict[str, Any]) -> None:
        rest_mins = float(cfg["ocv_rest_minutes"])
        deadline = now + rest_mins * 60.0
        detail = f"Phase 2/4: Resting {int(rest_mins)} min for OCV calibration"
        with self._lock:
            rec = self._ensure_record(sn)
            rec["state"] = CalibrationState.RESTING.value
            rec["phase_started_at"] = now
            rec["rest_deadline"] = deadline
            rec["status_detail"] = detail
            self._bottom_cutoff_since.pop(sn, None)
            self._persist()
        try:
            self._apply_phase_setpoints(sn, CalibrationState.RESTING.value)
        except Exception as exc:
            self._recover_or_abort(sn, reason=f"Modbus write failed entering RESTING: {exc}", outcome="error")
            return
        self._emit("state_changed", {"device_sn": sn, "state": CalibrationState.RESTING.value, "status_detail": detail})

    def _transition_to_recharging(self, sn: str, now: float, cfg: Dict[str, Any]) -> None:
        cal_a = float(cfg["calibration_current_a"])
        detail = f"Phase 3/4: Recharging in PRIORITY_BACKUP at {cal_a:g} A to 100%"
        with self._lock:
            rec = self._ensure_record(sn)
            rec["state"] = CalibrationState.RECHARGING.value
            rec["phase_started_at"] = now
            rec["rest_deadline"] = None
            rec["status_detail"] = detail
            self._standby_since.pop(sn, None)
            self._taper_since.pop(sn, None)
            self._persist()
        try:
            self._apply_phase_setpoints(sn, CalibrationState.RECHARGING.value)
        except Exception as exc:
            self._recover_or_abort(sn, reason=f"Modbus write failed entering RECHARGING: {exc}", outcome="error")
            return
        self._emit("state_changed", {"device_sn": sn, "state": CalibrationState.RECHARGING.value, "status_detail": detail})

    def _should_complete(
        self,
        sn: str,
        now: float,
        soc: Optional[float],
        pwr: Optional[float],
        batt_st: Optional[str],
        phase_started_at: Optional[float],
        cfg: Dict[str, Any],
        *,
        is_top_balance: bool,
    ) -> bool:
        if soc is None or pwr is None:
            return False
        if not (soc > 99.0 and -250.0 <= pwr <= 50.0):
            self._standby_since.pop(sn, None)
            self._taper_since.pop(sn, None)
            return False

        # Condition 1: Battery STANDBY for 5 minutes
        if batt_st == "STANDBY":
            st_since = self._standby_since.setdefault(sn, now)
            if (now - st_since) >= 300.0:
                return True
        else:
            self._standby_since.pop(sn, None)

        # Condition 2: Taper power held in [-250, 50] W for 15 minutes
        tp_since = self._taper_since.setdefault(sn, now)
        if (now - tp_since) >= 900.0:
            return True

        # Condition 3: Top-balance timeout reached
        if is_top_balance and phase_started_at is not None:
            timeout_s = float(cfg["top_balance_timeout_minutes"]) * 60.0
            if (now - phase_started_at) >= timeout_s:
                return True

        return False

    def _complete_calibration(self, sn: str, now: float, metrics: Dict[str, Any]) -> None:
        with self._lock:
            rec = self._ensure_record(sn)
            snapshot = rec.get("snapshot")
            rec["state"] = CalibrationState.COMPLETING.value
            rec["phase_started_at"] = now
            rec["status_detail"] = "Completing calibration and restoring profile"
            self._persist()

        self._emit("state_changed", {"device_sn": sn, "state": CalibrationState.COMPLETING.value, "status_detail": rec["status_detail"]})

        restore_mode = "restored_snapshot"
        detail = "BMS calibration completed and profile restored"
        try:
            restore_mode = self._restore_snapshot_or_repair(sn, snapshot, outage=False)
        except Exception as exc:
            logger.error("Error restoring profile after completion for %s: %s", sn, exc)
            detail = f"Calibration completed (restore warning: {exc})"

        post = {
            "soc": metrics["soc"],
            "soh": metrics["soh"],
            "effective_kwh": metrics["effective_energy_capacity_kwh"],
            "cell_skew_mv": metrics["cell_voltage_skew_mv"],
            "restore_mode": restore_mode,
        }
        with self._lock:
            rec = self._ensure_record(sn)
            self._record_history(rec, outcome="completed", reason=detail, now=now, post_metrics=post)
            rec["last_health_check"] = now
            if _is_finite_number(metrics.get("discharged_wh")):
                rec["baseline_discharged_wh"] = float(metrics["discharged_wh"])
            rec["state"] = CalibrationState.IDLE.value
            rec["started_at"] = None
            rec["phase_started_at"] = None
            rec["rest_deadline"] = None
            rec["snapshot"] = None
            rec["pre_metrics"] = None
            rec["status_detail"] = detail
            self._bottom_cutoff_since.pop(sn, None)
            self._standby_since.pop(sn, None)
            self._taper_since.pop(sn, None)
            self._persist()

        logger.info("BMS calibration completed for %s", sn)
        self._emit("state_changed", {"device_sn": sn, "state": CalibrationState.IDLE.value, "status_detail": detail})

    # ── Status Export (API / UI / MQTT) ────────────────────────────────────

    def get_status(self, device_sn: str) -> Dict[str, Any]:
        sn = self._norm_sn(device_sn)
        now = self._clock()
        metrics = self._get_live_snapshot_metrics(sn)
        discharged_kwh = self._ensure_baseline_anchor(sn, metrics["discharged_wh"])
        preflight_ok, preflight_reason = self.check_preflight(sn)

        with self._lock:
            rec = self._ensure_record(sn)
            cfg = dict(rec["config"])
            state = rec["state"]
            last_check = rec.get("last_health_check")
            rest_deadline = rec.get("rest_deadline")
            started_at = rec.get("started_at")
            phase_started_at = rec.get("phase_started_at")
            status_detail = rec.get("status_detail", "")
            history = list(rec.get("history", []))
            enabled = bool(self._data.get("enabled", False))

        days_since = (
            round(max(0.0, (now - float(last_check)) / 86400.0), 1)
            if last_check is not None and _is_finite_number(last_check)
            else None
        )
        last_check_iso = (
            datetime.fromtimestamp(float(last_check), tz=timezone.utc).isoformat()
            if last_check is not None and _is_finite_number(last_check)
            else None
        )
        rest_remaining_min = (
            round(max(0.0, (float(rest_deadline) - now) / 60.0), 1)
            if state == CalibrationState.RESTING.value and rest_deadline is not None
            else 0.0
        )
        due = bool(
            discharged_kwh >= float(cfg["usage_threshold_kwh"])
            or (days_since is not None and days_since >= float(cfg["max_interval_days"]))
        )

        return {
            "device_sn": sn,
            "enabled": enabled,
            "state": state,
            "is_active": state in ACTIVE_STATES,
            "status_detail": status_detail,
            "preflight_ready": preflight_ok,
            "preflight_reason": preflight_reason,
            "due": due,
            "discharged_since_kwh": discharged_kwh,
            "days_since_last_check": days_since,
            "last_health_check_iso": last_check_iso,
            "rest_remaining_min": rest_remaining_min,
            "started_at": started_at,
            "phase_started_at": phase_started_at,
            "rest_deadline": rest_deadline,
            "config": cfg,
            "history": history,
            "recovered_on_load": self._recovered_on_load,
        }
