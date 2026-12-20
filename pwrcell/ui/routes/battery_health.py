"""Battery Health, Opt-In BMS Calibration & Lovelace YAML Export API routes."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import yaml
from flask import Blueprint, jsonify, request

from ...client import PwrcellClient
from ...ha import generate_calibration_discovery_payloads, generate_discovery_payload

logger = logging.getLogger(__name__)


def _entity_id_for_field(client: PwrcellClient, device: Any, field_key: str) -> Optional[str]:
    if not device:
        return None
    if ".compound." in field_key:
        cid = field_key.split(".")[-1]
        cv = client.state.get_compound_view(cid, device_sn=device.serial_number)
        if cv is not None:
            info = generate_discovery_payload(cv, device)
            return f"{info['platform']}.{info['payload']['object_id']}"
    field = device.fields.get(field_key)
    if field is not None:
        info = generate_discovery_payload(field, device)
        return f"{info['platform']}.{info['payload']['object_id']}"
    # Fallback deterministic format matching generate_discovery_payload
    clean_sn = device.serial_number.strip().lower()
    sub_key = field_key.split(".", 1)[-1].replace(".", "_").lower()
    return f"sensor.{device.device_type}_{clean_sn}_{sub_key}"


def _build_lovelace_yaml(
    client: PwrcellClient,
    battery_sn: str,
    *,
    temp_unit: str = "C",
    include_calibration: Optional[bool] = None,
) -> str:
    """Build a 100% stock-card Home Assistant Lovelace sections view YAML for a battery cabinet."""
    bat = client.state.get_device(battery_sn)
    if not bat or bat.device_type != "battery":
        raise ValueError(f"Battery device '{battery_sn}' not found")

    inv = client.state.get_inverter()
    health_snap = client.battery_health.get_battery_health_snapshot(bat.serial_number) if getattr(client, "battery_health", None) else None
    module_indices = [m["index"] for m in (health_snap.get("modules") if health_snap else [])] or [1]
    mod_count = len(module_indices)

    cal_mgr = getattr(client, "calibration", None)
    if include_calibration is None:
        include_cal = bool(cal_mgr and getattr(cal_mgr, "enabled", False))
    else:
        include_cal = bool(include_calibration)

    is_f = str(temp_unit).strip().upper() == "F"
    t_sym = "°F" if is_f else "°C"
    t_spread_max = 15 if is_f else 8
    t_spread_warn = 6 if is_f else 3.5
    t_spread_crit = 10 if is_f else 5.5
    t_preflight = 59 if is_f else 15

    # Exact entity IDs derived from discovery generators
    e_soh = _entity_id_for_field(client, bat, "battery.compound.battery_soh")
    e_soc = _entity_id_for_field(client, bat, "battery.compound.battery_soc")
    e_pwr = _entity_id_for_field(client, bat, "battery.compound.battery_power")
    e_v = _entity_id_for_field(client, bat, "battery.compound.battery_voltage")
    e_rebus_v = _entity_id_for_field(client, bat, "battery.REbus_status.V")
    e_temp = _entity_id_for_field(client, bat, "battery.compound.battery_temperature")
    e_batt_st = _entity_id_for_field(client, bat, "battery.battery.State")
    e_bank_st = _entity_id_for_field(client, bat, "battery.REbus_status.St")
    e_cmin = _entity_id_for_field(client, bat, "battery.compound.min_cell_voltage")
    e_cmax = _entity_id_for_field(client, bat, "battery.compound.max_cell_voltage")
    e_skew = _entity_id_for_field(client, bat, "battery.health.cell_voltage_skew")
    e_vspread = _entity_id_for_field(client, bat, "battery.health.module_voltage_spread")
    e_tspread = _entity_id_for_field(client, bat, "battery.health.module_temperature_spread")
    e_whrtg = _entity_id_for_field(client, bat, "battery.battery.WHRtg")
    e_eff_kwh = _entity_id_for_field(client, bat, "battery.health.effective_energy_capacity")
    e_target_soc = _entity_id_for_field(client, bat, "battery.health.target_soc")
    e_eta_h = _entity_id_for_field(client, bat, "battery.health.estimated_runtime")
    e_eta_ts = _entity_id_for_field(client, bat, "battery.health.estimated_target_time")
    e_chg_wh = _entity_id_for_field(client, bat, "battery.compound.battery_imported_energy")
    e_dis_wh = _entity_id_for_field(client, bat, "battery.compound.battery_exported_energy")
    e_mod_tmin = _entity_id_for_field(client, bat, "battery.lithium_ion_string.ModTmpMin")
    e_mod_tmax = _entity_id_for_field(client, bat, "battery.lithium_ion_string.ModTmpMax")
    e_mod_tavg = _entity_id_for_field(client, bat, "battery.lithium_ion_string.ModTmpAvg")
    e_achamax = _entity_id_for_field(client, bat, "battery.battery.AChaMax")
    e_adismax = _entity_id_for_field(client, bat, "battery.battery.ADisChaMax")

    e_inv_st = _entity_id_for_field(client, inv, "inverter.compound.inverter_state") if inv else None
    e_sys_md = _entity_id_for_field(client, inv, "inverter.compound.system_mode") if inv else None

    cal_ids: Dict[str, str] = {}
    for entry in generate_calibration_discovery_payloads(bat):
        cal_ids[entry["key"]] = f"{entry['platform']}.{entry['payload']['object_id']}"

    mod_entities = {}
    for idx in module_indices:
        mod_entities[idx] = {
            "soh": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModSoH"),
            "soc": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModSoC"),
            "pack_v": _entity_id_for_field(client, bat, f"battery.DCB105_warranty.DCB105_module.{idx}.PackV"),
            "cv_avg": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModCellVAvg"),
            "cv_min": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModCellVMin"),
            "cv_max": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModCellVMax"),
            "skew": _entity_id_for_field(client, bat, f"battery.health.module.{idx}.cell_voltage_skew"),
            "t_avg": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModCellTmpAvg"),
            "t_min": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModCellTmpMin"),
            "t_max": _entity_id_for_field(client, bat, f"battery.lithium_ion_string.lithium_ion_string_module.{idx}.ModCellTmpMax"),
        }

    # Build dynamic markdown diagnostic table template
    mod_map_entries = ", ".join(
        f"({idx}, '{m['soh']}', '{m['soc']}', '{m['pack_v']}', '{m['cv_avg']}', '{m['cv_min']}', '{m['cv_max']}', '{m['skew']}', '{m['t_avg']}', '{m['t_min']}', '{m['t_max']}')"
        for idx, m in mod_entities.items()
    )
    summary_md = (
        f"{{%- set mods = [{mod_map_entries}] -%}}\n"
        "{%- set ns = namespace(rows=[], pvs=[], cavgs=[], sohs=[]) -%}\n"
        "{%- for idx, e_soh, e_soc, e_pv, e_cva, e_cvn, e_cvx, e_sk, e_ta, e_tn, e_tx in mods -%}\n"
        "  {%- set soh = states(e_soh) | float(0) -%}\n"
        "  {%- set pv = states(e_pv) | float(0) -%}\n"
        "  {%- set cva = states(e_cva) | float(0) -%}\n"
        "  {%- set ns.pvs = ns.pvs + [pv] -%}\n"
        "  {%- set ns.cavgs = ns.cavgs + [cva] -%}\n"
        "  {%- set ns.sohs = ns.sohs + [soh] -%}\n"
        "  {%- set ns.rows = ns.rows + [dict(m=idx, soh=soh, soc=states(e_soc)|float(0), pv=pv, cva=cva, cvn=states(e_cvn)|float(0), cvx=states(e_cvx)|float(0), sk=states(e_sk)|int(0), ta=states(e_ta)|float(0), tn=states(e_tn)|float(0), tx=states(e_tx)|float(0))] -%}\n"
        "{%- endfor -%}\n"
        f"{{%- set mean_pv = (ns.pvs | sum / {mod_count}) if ns.pvs else 0 -%}}\n"
        f"{{%- set pack_soh = states('{e_soh}') | float(0) -%}}\n"
        f"{{%- set pack_soc = states('{e_soc}') | float(0) -%}}\n"
        f"{{%- set pack_v = states('{e_v}') | float(0) -%}}\n"
        f"{{%- set pack_skew = states('{e_skew}') | int(0) -%}}\n"
        f"{{%- set eff_kwh = states('{e_eff_kwh}') | float(0) -%}}\n"
        f"{{%- set nom_kwh = (states('{e_whrtg}') | float(0)) / 1000 -%}}\n"
        f"{{%- set chg_mwh = (states('{e_chg_wh}') | float(0)) / 1000000 -%}}\n"
        f"{{%- set dis_mwh = (states('{e_dis_wh}') | float(0)) / 1000000 -%}}\n"
        "{%- set rte = ((dis_mwh / chg_mwh) * 100) | round(1) if chg_mwh > 0 else 0 -%}\n"
        f"**Effective Capacity:** `{{{{ eff_kwh }}}} kWh` of `{{{{ nom_kwh | round(1) }}}} kWh` (`{{{{ pack_soh }}}}%` SoH) · **Lifetime:** `{{{{ dis_mwh | round(2) }}}} MWh` out / `{{{{ chg_mwh | round(2) }}}} MWh` in (`{{{{ rte }}}}%` DC RTE)\n\n"
        f"| Mod | SoH | SoC | Module V (Δ Mean) | Cell V Avg (Min–Max) | Skew | Temp ({t_sym}) | ΔT |\n"
        "|:---:|---:|---:|---:|---:|---:|---:|---:|\n"
        "{% for r in ns.rows -%}\n"
        "{%- set dv = ((r.pv - mean_pv) * 1000) | round(0) | int -%}\n"
        f"| **M{{{{ r.m }}}}** | {{{{ '%.1f'|format(r.soh) }}}}% | {{{{ '%.1f'|format(r.soc) }}}}% | {{{{ '%.2f'|format(r.pv) }}}} V (`{{{{ '+' ~ dv if dv >= 0 else dv }}}} mV`) | {{{{ '%.3f'|format(r.cva) }}}} V ({{{{ '%.3f'|format(r.cvn) }}}}–{{{{ '%.3f'|format(r.cvx) }}}}) | `{{{{ r.sk }}}} mV` | {{{{ '%.1f'|format(r.ta) }}}}{t_sym} | `{{{{ '%.1f'|format(r.tx - r.tn) }}}}{t_sym}` |\n"
        "{% endfor -%}\n"
        f"| **Pack** | **{{{{ '%.1f'|format(pack_soh) }}}}%** | **{{{{ '%.1f'|format(pack_soc) }}}}%** | **{{{{ '%.1f'|format(pack_v) }}}} V** | **{{{{ '%.3f'|format(ns.cavgs|sum / {mod_count}) }}}} V** | **`{{{{ pack_skew }}}} mV`** | **{{{{ states('{e_mod_tavg}') }}}}{t_sym}** | **`{{{{ states('{e_tspread}') }}}}{t_sym}`** |"
    )

    badges: List[Dict[str, Any]] = []
    if include_cal:
        badges.append({"type": "entity", "entity": cal_ids["health_check_state"], "name": "Health Check", "show_name": True, "show_state": True, "color": "cyan"})
    badges.extend([
        {"type": "entity", "entity": e_batt_st, "name": "State", "show_name": True, "show_state": True},
        {"type": "entity", "entity": e_bank_st, "name": "Bank", "show_name": True, "show_state": True},
        {"type": "entity", "entity": e_soc, "name": "Pack SoC", "show_name": True, "show_state": True},
        {"type": "entity", "entity": e_pwr, "name": "Power", "show_name": True, "show_state": True},
        {"type": "entity", "entity": e_v, "name": "Pack DC V", "show_name": True, "show_state": True},
        {"type": "entity", "entity": e_rebus_v, "name": "REbus V", "show_name": True, "show_state": True},
        {"type": "entity", "entity": e_temp, "name": "Converter Temp", "show_name": True, "show_state": True},
    ])

    sections: List[Dict[str, Any]] = []

    # Section 0: Pack Health & N-Module Diagnostic Summary
    sections.append({
        "type": "grid",
        "column_span": 2,
        "cards": [
            {"type": "heading", "heading": f"Pack Health & {mod_count}-Module Diagnostic Summary", "heading_style": "title", "icon": "mdi:battery-heart-variant"},
            {"type": "gauge", "entity": e_soh, "name": "Pack State of Health", "min": 60, "max": 100, "needle": True, "grid_options": {"columns": 6}, "segments": [{"from": 60, "color": "#db4437"}, {"from": 75, "color": "#ffa600"}, {"from": 85, "color": "#43a047"}]},
            {"type": "gauge", "entity": e_skew, "name": "Pack Cell Skew", "min": 0, "max": 60, "needle": True, "grid_options": {"columns": 6}, "segments": [{"from": 0, "color": "#43a047"}, {"from": 25, "color": "#ffa600"}, {"from": 50, "color": "#db4437"}]},
            {"type": "gauge", "entity": e_vspread, "name": "Module V Spread", "min": 0, "max": 0.5, "needle": True, "grid_options": {"columns": 6}, "segments": [{"from": 0, "color": "#43a047"}, {"from": 0.2, "color": "#ffa600"}, {"from": 0.35, "color": "#db4437"}]},
            {"type": "gauge", "entity": e_tspread, "name": f"Module Temp Spread ({t_sym})", "min": 0, "max": t_spread_max, "needle": True, "grid_options": {"columns": 6}, "segments": [{"from": 0, "color": "#43a047"}, {"from": t_spread_warn, "color": "#ffa600"}, {"from": t_spread_crit, "color": "#db4437"}]},
            {"type": "markdown", "content": summary_md, "grid_options": {"columns": "full"}},
        ],
    })

    # Section 1 (optional): BMS Calibration & Health Check
    if include_cal:
        cal_heading_badges = [{"type": "entity", "entity": cal_ids["health_check_state"], "show_state": True}]
        if e_sys_md:
            cal_heading_badges.append({"type": "entity", "entity": e_sys_md, "show_state": True})
        cal_heading_badges.extend([
            {"type": "entity", "entity": e_achamax, "show_state": True},
            {"type": "entity", "entity": e_adismax, "show_state": True},
        ])
        inv_expr = f"states('{e_inv_st}')" if e_inv_st else "'GRID_CONNECTED'"
        cal_md = (
            f"**State:** `{{{{ states('{cal_ids['health_check_state']}') }}}}` · "
            f"**Discharged:** `{{{{ states('{cal_ids['discharged_since_health_check']}') }}}} / {{{{ states('{cal_ids['health_check_usage_threshold']}') }}}} kWh` · "
            f"**Elapsed:** `{{{{ states('{cal_ids['days_since_last_health_check']}') }}}} / {{{{ states('{cal_ids['health_check_max_days']}') }}}} d` · "
            f"**Pre-flight:** {{{{ {inv_expr} }}}} / Min Mod `{{{{ states('{e_mod_tmin}') }}}} {t_sym}` (requires `>{t_preflight} {t_sym}`)\n\n"
            f"{{{{ states('{cal_ids['health_check_status_detail']}') }}}}"
        )
        sections.append({
            "type": "grid",
            "column_span": 2,
            "cards": [
                {"type": "heading", "heading": "BMS Calibration & Health Check", "heading_style": "title", "icon": "mdi:battery-sync", "badges": cal_heading_badges},
                {"type": "markdown", "content": cal_md, "grid_options": {"columns": "full"}},
                {"type": "tile", "entity": cal_ids["health_check_state"], "name": "Calibration State", "grid_options": {"columns": 6}},
                {"type": "tile", "entity": cal_ids["discharged_since_health_check"], "name": "Discharged Since Check", "grid_options": {"columns": 6}},
                {"type": "tile", "entity": cal_ids["days_since_last_health_check"], "name": "Days Since Check", "grid_options": {"columns": 6}},
                {"type": "tile", "entity": cal_ids["last_health_check"], "name": "Last Health Check", "grid_options": {"columns": 6}},
                {"type": "heading", "heading": "Calibration Controls & Thresholds", "heading_style": "subtitle", "icon": "mdi:tune"},
                {"type": "tile", "entity": cal_ids["start_health_check"], "name": "Start Health Check", "grid_options": {"columns": 6}},
                {"type": "tile", "entity": cal_ids["abort_health_check"], "name": "Abort Health Check", "grid_options": {"columns": 6}},
                {"type": "tile", "entity": cal_ids["health_check_usage_threshold"], "name": "Usage Threshold (kWh)", "grid_options": {"columns": 6}, "features": [{"type": "numeric-input", "style": "buttons"}]},
                {"type": "tile", "entity": cal_ids["health_check_max_days"], "name": "Max Interval (Days)", "grid_options": {"columns": 6}, "features": [{"type": "numeric-input", "style": "buttons"}]},
                {"type": "tile", "entity": cal_ids["health_check_current"], "name": "Calibration Current (A)", "grid_options": {"columns": 6}, "features": [{"type": "numeric-input", "style": "buttons"}]},
                {"type": "tile", "entity": cal_ids["health_check_discharge_mode"], "name": "Discharge Mode", "grid_options": {"columns": 6}},
                {"type": "history-graph", "title": "Calibration Power & Taper Curve (12h)", "hours_to_show": 12, "entities": [e_pwr, e_soc, e_skew], "grid_options": {"columns": 12}},
                {"type": "statistics-graph", "title": "Effective Capacity Trend (90d)", "days_to_show": 90, "stat_types": ["mean"], "chart_type": "line", "entities": [e_eff_kwh], "grid_options": {"columns": 12}},
            ],
        })

    # Section 2: Module SoH & SoC
    sections.append({
        "type": "grid",
        "cards": [
            {"type": "heading", "heading": "Module State of Health & Charge", "heading_style": "title", "icon": "mdi:battery-check"},
            *[
                {"type": "tile", "entity": mod_entities[i]["soh"], "name": f"Module {i} SoH", "grid_options": {"columns": 6}}
                for i in module_indices
            ],
            {"type": "statistics-graph", "title": "Module SoH Long-Term Trend (90d)", "days_to_show": 90, "stat_types": ["mean"], "chart_type": "line", "entities": [mod_entities[i]["soh"] for i in module_indices], "grid_options": {"columns": "full"}},
            {"type": "history-graph", "title": "Module State of Charge Tracking (24h)", "hours_to_show": 24, "entities": [mod_entities[i]["soc"] for i in module_indices], "grid_options": {"columns": "full"}},
        ],
    })

    # Section 3: Cell Skew & Voltage Balance
    sections.append({
        "type": "grid",
        "cards": [
            {"type": "heading", "heading": "Cell Skew & Voltage Balance", "heading_style": "title", "icon": "mdi:sine-wave"},
            *[
                {"type": "tile", "entity": mod_entities[i]["skew"], "name": f"Module {i} Cell Skew", "grid_options": {"columns": 6}}
                for i in module_indices
            ],
            {"type": "history-graph", "title": "Cell Voltage Skew: Pack vs Modules (24h)", "hours_to_show": 24, "entities": [e_skew] + [mod_entities[i]["skew"] for i in module_indices], "grid_options": {"columns": "full"}},
            {"type": "history-graph", "title": "Cell Voltages & Pack Envelope (24h)", "hours_to_show": 24, "entities": [e_cmin, e_cmax] + [mod_entities[i]["cv_avg"] for i in module_indices], "grid_options": {"columns": "full"}},
        ],
    })

    # Section 4: Module Temperatures & Thermal Gradient
    sections.append({
        "type": "grid",
        "cards": [
            {"type": "heading", "heading": "Module Temperatures & Thermal Gradient", "heading_style": "title", "icon": "mdi:thermometer"},
            *[
                {"type": "tile", "entity": mod_entities[i]["t_avg"], "name": f"Module {i} Avg Temp", "grid_options": {"columns": 6}}
                for i in module_indices
            ],
            {"type": "history-graph", "title": "Module Temperatures & Envelope (24h)", "hours_to_show": 24, "entities": [e_mod_tmin, e_mod_tmax] + [mod_entities[i]["t_avg"] for i in module_indices], "grid_options": {"columns": "full"}},
            {"type": "history-graph", "title": "Cabinet Thermal Spread ΔT (24h)", "hours_to_show": 24, "entities": [e_tspread], "grid_options": {"columns": "full"}},
        ],
    })

    # Section 5: Module Pack Voltages & Capacity / ETA
    sections.append({
        "type": "grid",
        "cards": [
            {"type": "heading", "heading": "Module Pack Voltages & Throughput", "heading_style": "title", "icon": "mdi:flash"},
            *[
                {"type": "tile", "entity": mod_entities[i]["pack_v"], "name": f"Module {i} Voltage", "grid_options": {"columns": 6}}
                for i in module_indices
            ],
            {"type": "history-graph", "title": "Module Pack Voltages (24h)", "hours_to_show": 24, "entities": [mod_entities[i]["pack_v"] for i in module_indices], "grid_options": {"columns": "full"}},
            {"type": "heading", "heading": "Pack Capacity, Target ETA & Lifetime Energy", "heading_style": "subtitle", "icon": "mdi:battery-clock"},
            {"type": "tile", "entity": e_whrtg, "name": "Nameplate Capacity", "grid_options": {"columns": 6}},
            {"type": "tile", "entity": e_eff_kwh, "name": "Effective Capacity", "grid_options": {"columns": 6}},
            {"type": "tile", "entity": e_target_soc, "name": "Target SoC", "grid_options": {"columns": 6}},
            {"type": "tile", "entity": e_eta_h, "name": "Time to Target", "grid_options": {"columns": 6}},
            {"type": "tile", "entity": e_eta_ts, "name": "Estimated Target Time", "grid_options": {"columns": 6}},
            {"type": "tile", "entity": e_chg_wh, "name": "Lifetime Charged", "grid_options": {"columns": 6}},
            {"type": "tile", "entity": e_dis_wh, "name": "Lifetime Discharged", "grid_options": {"columns": 6}},
            {"type": "tile", "entity": e_temp, "name": "Converter Temp", "grid_options": {"columns": 6}},
        ],
    })

    view_doc = {
        "title": "Battery Health",
        "path": "battery-health",
        "icon": "mdi:battery-heart-variant",
        "type": "sections",
        "max_columns": 2,
        "badges": badges,
        "sections": sections,
    }
    return yaml.safe_dump(view_doc, sort_keys=False, allow_unicode=True, width=140)


def create_blueprint(client: PwrcellClient) -> Blueprint:
    bp = Blueprint("battery_health", __name__)

    @bp.route("/api/battery_health")
    def get_battery_health():
        cal_mgr = getattr(client, "calibration", None)
        bh_calc = getattr(client, "battery_health", None)
        batteries: List[Dict[str, Any]] = []
        for dev in client.state.get_devices_by_type("battery"):
            snap = bh_calc.get_battery_health_snapshot(dev.serial_number) if bh_calc else None
            cal = cal_mgr.get_status(dev.serial_number) if cal_mgr else None
            batteries.append({
                "serial_number": dev.serial_number,
                "model_name": dev.model_name,
                "online": dev.online,
                "health": snap,
                "calibration": cal,
            })
        return jsonify({
            "calibration_enabled": bool(cal_mgr and cal_mgr.enabled),
            "batteries": batteries,
        })

    @bp.route("/api/battery_health/calibration/enabled", methods=["POST"])
    def set_calibration_enabled():
        cal_mgr = getattr(client, "calibration", None)
        if cal_mgr is None:
            return jsonify({"error": "Calibration manager not available"}), 503
        data = request.get_json(silent=True) or {}
        if "enabled" not in data or not isinstance(data["enabled"], bool):
            return jsonify({"error": "Boolean field 'enabled' is required"}), 400
        enabled = cal_mgr.set_enabled(data["enabled"])
        return jsonify({"enabled": enabled})

    @bp.route("/api/battery_health/<serial_number>/calibration/start", methods=["POST"])
    def start_calibration(serial_number: str):
        cal_mgr = getattr(client, "calibration", None)
        if cal_mgr is None:
            return jsonify({"error": "Calibration manager not available"}), 503
        ok, reason = cal_mgr.start_calibration(serial_number)
        status = cal_mgr.get_status(serial_number)
        if not ok:
            return jsonify({"error": reason, "calibration": status}), 400
        return jsonify({"message": reason, "calibration": status})

    @bp.route("/api/battery_health/<serial_number>/calibration/abort", methods=["POST"])
    def abort_calibration(serial_number: str):
        cal_mgr = getattr(client, "calibration", None)
        if cal_mgr is None:
            return jsonify({"error": "Calibration manager not available"}), 503
        ok, reason = cal_mgr.abort_calibration(serial_number, reason="Aborted via Web Explorer")
        status = cal_mgr.get_status(serial_number)
        if not ok:
            return jsonify({"error": reason, "calibration": status}), 400
        return jsonify({"message": reason, "calibration": status})

    @bp.route("/api/battery_health/<serial_number>/calibration/config", methods=["POST"])
    def update_calibration_config(serial_number: str):
        cal_mgr = getattr(client, "calibration", None)
        if cal_mgr is None:
            return jsonify({"error": "Calibration manager not available"}), 503
        updates = request.get_json(silent=True)
        if not isinstance(updates, dict):
            return jsonify({"error": "JSON object body required"}), 400
        cfg = cal_mgr.update_config(serial_number, updates)
        return jsonify({"config": cfg, "calibration": cal_mgr.get_status(serial_number)})

    @bp.route("/api/battery_health/<serial_number>/lovelace_yaml")
    def get_lovelace_yaml(serial_number: str):
        temp_unit = request.args.get("temp_unit", "C").strip().upper()
        if temp_unit not in ("C", "F"):
            temp_unit = "C"
        inc_raw = request.args.get("include_calibration")
        inc_cal: Optional[bool] = None
        if inc_raw is not None:
            inc_cal = inc_raw.strip().lower() in ("1", "true", "yes")
        try:
            yaml_str = _build_lovelace_yaml(
                client,
                serial_number,
                temp_unit=temp_unit,
                include_calibration=inc_cal,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404
        return jsonify({
            "serial_number": serial_number.upper(),
            "temp_unit": temp_unit,
            "yaml": yaml_str,
        })

    return bp
