"""Turn a raw /printer/objects/query status dict into one compact, model-friendly summary."""
from __future__ import annotations

# Klipper names a second and later extruder extruder1, extruder2, ... (multi-tool and toolchanger
# printers). Klipper answers an object it doesn't have with {}, so asking for a few is harmless.
EXTRUDER_OBJECTS = ["extruder"] + [f"extruder{i}" for i in range(1, 8)]
STATUS_OBJECTS = ["webhooks", *EXTRUDER_OBJECTS, "heater_bed", "print_stats", "toolhead",
                  "display_status", "fan", "gcode_move", "virtual_sdcard", "idle_timeout"]


def _r(v, nd=1):
    return None if v is None else round(float(v), nd)


def summarize_status(status: dict) -> dict:
    wh = status.get("webhooks") or {}
    th = status.get("toolhead") or {}
    extruders = [n for n in EXTRUDER_OBJECTS if status.get(n)]
    active = th.get("extruder") or "extruder"
    e0 = status.get("extruder") or {}
    ex = status.get(active) or e0
    bed = status.get("heater_bed") or {}
    ps = status.get("print_stats") or {}
    ds = status.get("display_status") or {}
    fan = status.get("fan") or {}
    gm = status.get("gcode_move") or {}
    progress = ds.get("progress")
    origin = gm.get("homing_origin") or []
    pos = th.get("position") or []
    return {
        "klippy": {"state": wh.get("state", "unknown"), "message": (wh.get("state_message") or "").strip()},
        "job": {
            "state": ps.get("state"),
            "filename": ps.get("filename") or None,
            "progress_percent": None if progress is None else int(round(float(progress) * 100)),
            "print_duration_s": _r(ps.get("print_duration"), 0),
            "total_duration_s": _r(ps.get("total_duration"), 0),
            "filament_used_mm": _r(ps.get("filament_used"), 0),
        },
        "temps": {
            "extruder": {"actual": _r(e0.get("temperature")), "target": _r(e0.get("target"))},
            "bed": {"actual": _r(bed.get("temperature")), "target": _r(bed.get("target"))},
            # The other extruders of a multi-tool printer, each under its Klipper name.
            **{n: {"actual": _r(status[n].get("temperature")), "target": _r(status[n].get("target"))}
               for n in extruders if n != "extruder"},
        },
        "fan_percent": None if fan.get("speed") is None else int(round(float(fan["speed"]) * 100)),
        # The active extruder's; on a multi-tool printer each extruder keeps its own.
        "pressure_advance": ex.get("pressure_advance"),
        **({"active_extruder": active,
            "pressure_advance_by_extruder": {n: status[n].get("pressure_advance") for n in extruders}}
           if len(extruders) > 1 else {}),
        "z_offset": _r(origin[2], 3) if len(origin) > 2 else None,
        "speed_factor": gm.get("speed_factor"),
        "flow_factor": gm.get("extrude_factor"),
        "position": [round(float(v), 2) for v in pos[:3]],
        "homed_axes": th.get("homed_axes"),
        # Klipper is still working through commands (a macro, homing, a print move queue).
        "busy": (status.get("idle_timeout") or {}).get("state") == "Printing",
    }
