from __future__ import annotations
from pathlib import Path
import asyncio
import os
import difflib
import re
import time
import importlib.metadata
from urllib.parse import quote, urlsplit
from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ToolAnnotations
from .config import load_config
from .client import MoonrakerClient
from .errors import ApiError, NoReply, NotFound, Refused, PrinterNotReady
from . import gate
from . import gcode
from . import outcomes
from .status import summarize_status, STATUS_OBJECTS, _r

try:
    _VERSION = importlib.metadata.version("klipper-mcp")
except importlib.metadata.PackageNotFoundError:
    _VERSION = "0.0.0"

mcp = MCPServer("klipper", version=_VERSION)

RESULT_MAP = {"completed": "success", "cancelled": "cancelled"}  # everything else -> "error"


def _client() -> MoonrakerClient:
    return MoonrakerClient(load_config())


def _err(e: ApiError) -> dict:
    if isinstance(e, NoReply):
        return {"error": str(e), "sent_no_reply": True,
                "next": ("Don't send it again. Check get_printer_status, or call wait_until_idle "
                         "to wait for the printer to finish.")}
    return {"error": str(e)}


def summarize_job(job: dict) -> dict:
    meta = job.get("metadata") or {}
    dur = job.get("total_duration")
    return {
        "job_id": job.get("job_id"),
        "filename": job.get("filename"),
        "result": RESULT_MAP.get(job.get("status"), "error"),
        "moonraker_status": job.get("status"),
        "ended_at": job.get("end_time"),
        "duration_min": None if dur is None else int(round(dur / 60)),
        "filament_g": None if meta.get("filament_weight_total") is None else round(meta["filament_weight_total"], 1),
        "layer_height": meta.get("layer_height"),
        "filament_name": meta.get("filament_name"),
    }


@mcp.tool()
async def get_printer_status() -> dict:
    """Live printer state in one call: Klipper state (ready/shutdown/error + message), current job
    (state, file, progress, durations), extruder and bed actual/target temps, fan, pressure advance,
    live Z offset, speed/flow factors, toolhead position. Read-only. Use this before any control."""
    try:
        async with _client() as c:
            return summarize_status(await c.objects_query(STATUS_OBJECTS))
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def get_printer_info() -> dict:
    """Klipper host info: state and the full state message (e.g. why it is shut down and how to
    recover), Klipper version, hostname. Read-only."""
    try:
        async with _client() as c:
            info = await c.printer_info()
        return {"state": info.get("state"), "message": (info.get("state_message") or "").strip(),
                "software_version": info.get("software_version"), "hostname": info.get("hostname")}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def list_print_history(limit: int = 10) -> dict:
    """Recent print jobs from Moonraker's history, newest first: result (success/cancelled/error),
    duration, filament grams, layer height, filament preset. Read-only."""
    try:
        async with _client() as c:
            jobs = await c.history_list(limit=max(1, min(limit, 100)))
        return {"count": len(jobs), "jobs": [summarize_job(j) for j in jobs]}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def list_gcode_files(limit: int = 50) -> dict:
    """G-code files staged on the printer (Moonraker 'gcodes' root), newest first. Read-only."""
    try:
        async with _client() as c:
            files = await c.files_list("gcodes")
        files = sorted(files, key=lambda f: f.get("modified", 0), reverse=True)
        shown = files[:max(1, limit)]
        return {"count": len(shown), "total": len(files),
                "files": [{"path": f.get("path"), "size": f.get("size"), "modified": f.get("modified")}
                          for f in shown]}
    except ApiError as e:
        return _err(e)


_HEATERS = {"bed": "heater_bed", "heater_bed": "heater_bed"}
_EXTRUDER = re.compile(r"extruder\d*")
_GCODE_SUFFIXES = {".gcode", ".gco", ".g", ".ufp"}


async def _ready_and_status(c) -> tuple[dict, dict]:
    """Return (printer_info, status_summary); raise PrinterNotReady if Klipper is not ready."""
    info = await c.printer_info()
    gate.require_ready(info)
    return info, summarize_status(await c.objects_query(STATUS_OBJECTS))


def _job_preview(st: dict) -> dict:
    return {"filename": st["job"]["filename"], "job_state": st["job"]["state"],
            "progress_percent": st["job"]["progress_percent"]}


@mcp.tool()
async def set_temperature(heater: str, target: float, confirm_id: str | None = None) -> dict:
    """Set a heater target. heater: 'extruder', 'bed', or on a multi-tool printer another extruder
    by its Klipper name ('extruder1', 'extruder2', ...). Hard ceilings: extruder 300C, bed 110C.
    Refused unless Klipper is ready.
    TWO-PHASE: the first call returns a preview and a confirm_id, and changes nothing; ask the user,
    then call again with the same arguments and that confirm_id."""
    try:
        h = heater if _EXTRUDER.fullmatch(heater or "") else _HEATERS.get(heater)
        if not h:
            return {"error": f"unknown heater '{heater}' (use 'extruder', 'extruder1', ... or 'bed')"}
        is_extruder = h != "heater_bed"
        gate.check_bounds(**({"extruder_c": target} if is_extruder else {"bed_c": target}))
        gcode = f"SET_HEATER_TEMPERATURE HEATER={h} TARGET={float(target):g}"
        async with _client() as c:
            _, st = await _ready_and_status(c)
            temps = st["temps"].get(h if is_extruder else "bed")
            if temps is None:
                return {"error": f"this printer has no '{h}'",
                        "extruders": [n for n in st["temps"] if n != "bed"]}
            cur = temps["actual"]
            if ask := gate.confirm("set_temperature", {"heater": h, "target_c": target, "current_c": cur,
                                                       "gcode": gcode}, gcode, confirm_id):
                return ask
            await c.gcode_script(gcode)
        return {"ok": True, "action": "set_temperature", "heater": h, "target_c": target}
    except (Refused, PrinterNotReady, ApiError) as e:
        return _err(e)


_JOB_METHODS = {"pause_print": "print_pause", "resume_print": "print_resume", "cancel_print": "print_cancel"}


async def _job_control(action: str, confirm_id: str | None) -> dict:
    try:
        async with _client() as c:
            _, st = await _ready_and_status(c)
            # Bound to the job: an approval to cancel one print can't cancel the next one.
            if ask := gate.confirm(action, _job_preview(st), st["job"]["filename"], confirm_id):
                return ask
            await getattr(c, _JOB_METHODS[action])()
        return {"ok": True, "action": action, "was": _job_preview(st)}
    except (PrinterNotReady, ApiError) as e:
        return _err(e)


@mcp.tool()
async def pause_print(confirm_id: str | None = None) -> dict:
    """Pause the running print.
    TWO-PHASE: the first call returns a preview and a confirm_id, and changes nothing; ask the user,
    then call again with the same arguments and that confirm_id."""
    return await _job_control("pause_print", confirm_id)


@mcp.tool()
async def resume_print(confirm_id: str | None = None) -> dict:
    """Resume a paused print.
    TWO-PHASE: the first call returns a preview and a confirm_id, and changes nothing; ask the user,
    then call again with the same arguments and that confirm_id."""
    return await _job_control("resume_print", confirm_id)


@mcp.tool()
async def cancel_print(confirm_id: str | None = None) -> dict:
    """Cancel the running print (irreversible).
    TWO-PHASE: the first call returns a preview and a confirm_id, and changes nothing; ask the user,
    then call again with the same arguments and that confirm_id."""
    return await _job_control("cancel_print", confirm_id)


@mcp.tool()
async def tune_live(pressure_advance: float | None = None, z_offset: float | None = None,
                    flow_percent: float | None = None, fan_percent: float | None = None,
                    confirm_id: str | None = None) -> dict:
    """Live-tune the running (or next) print: pressure_advance (0..1), z_offset in mm (-2..2, absolute
    baby-step offset), flow_percent (50..150), fan_percent (0..100). Sends each provided value as its
    own gcode line, in sequence, under a single confirmation. Refused unless Klipper is ready.
    TWO-PHASE: the first call returns a preview (the exact gcode lines and current values) and a
    confirm_id, and changes nothing; ask the user, then call again with the same arguments and that
    confirm_id."""
    try:
        lines = gate.tune_gcode(pressure_advance, z_offset, flow_percent, fan_percent)
        if not lines:
            return {"error": "nothing_to_tune"}
        gate.check_bounds(pressure_advance=pressure_advance, z_offset=z_offset,
                          flow_percent=flow_percent, fan_percent=fan_percent)
        async with _client() as c:
            _, st = await _ready_and_status(c)
            current = {"pressure_advance": st["pressure_advance"], "z_offset": st["z_offset"],
                       "flow_factor": st["flow_factor"], "fan_percent": st["fan_percent"]}
            if ask := gate.confirm("tune_live", {"gcode": lines, "current": current}, lines, confirm_id):
                return ask
            for i, line in enumerate(lines):
                try:
                    await c.gcode_script(line)
                except NoReply as e:
                    return {**_err(e), "sent": lines[:i], "no_reply_for": line, "not_sent": lines[i + 1:]}
                except ApiError as e:
                    return {"error": str(e), "sent": lines[:i], "not_sent": lines[i:]}
        return {"ok": True, "action": "tune_live", "sent": lines}
    except (Refused, PrinterNotReady, ApiError) as e:
        return _err(e)


@mcp.tool()
async def send_gcode(script: str, confirm_id: str | None = None) -> dict:
    """Send raw G-code / a Klipper macro, VERBATIM: no rewriting. Multiple lines are allowed and all
    execute under the single confirmation. Every line is read first: a temperature, pressure advance,
    Z offset or flow value outside the limits of set_temperature/tune_live is refused, and the
    preview's `checks` names each line that heats, moves, restarts, saves config or runs one of the
    printer's own macros. The checks can't see inside a macro, so read the preview. The general
    actuator behind the specific tools; prefer those. Refused unless Klipper is ready.
    TWO-PHASE: the first call returns a preview and a confirm_id, and changes nothing; ask the user,
    then call again with the same arguments and that confirm_id."""
    try:
        script = script.strip()
        if not script:
            return {"error": "empty_script"}
        async with _client() as c:
            _, st = await _ready_and_status(c)
            macros = {n.split(" ", 1)[1].upper() for n in await c.objects_list() if n.startswith("gcode_macro ")}
            checks = gcode.review(script, macros)
            if ask := gate.confirm("send_gcode", {"gcode": script, "checks": checks, **_job_preview(st)},
                                   script, confirm_id):
                return ask
            await c.gcode_script(script)
        return {"ok": True, "action": "send_gcode", "sent": script}
    except (PrinterNotReady, ApiError) as e:
        return _err(e)


@mcp.tool()
async def firmware_restart(confirm_id: str | None = None) -> dict:
    """FIRMWARE_RESTART: recover Klipper from a shutdown state (e.g. after power-cycling the printer).
    Does NOT require Klipper to be ready (it is the fix for not-ready).
    TWO-PHASE: the first call returns a preview (the current state message) and a confirm_id, and
    changes nothing; ask the user, then call again with the same arguments and that confirm_id."""
    try:
        async with _client() as c:
            info = await c.printer_info()
            if ask := gate.confirm("firmware_restart", {
                    "klippy_state": info.get("state"),
                    "klippy_message": (info.get("state_message") or "").strip()}, None, confirm_id):
                return ask
            await c.firmware_restart()
        return {"ok": True, "action": "firmware_restart", "was_state": info.get("state")}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def emergency_stop() -> dict:
    """EMERGENCY STOP: immediately halts the printer (Klipper enters shutdown; heaters and motors off).
    Acts at once, no preview, because a delay would defeat its purpose. Recover with firmware_restart."""
    try:
        async with _client() as c:
            await c.emergency_stop()
        return {"ok": True, "action": "emergency_stop"}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def start_print(path: str, confirm_id: str | None = None) -> dict:
    """Start a print. path = a LOCAL gcode file on this server (e.g. one saved by orcaslicer-mcp's
    save_gcode; it is uploaded to the printer under its basename) OR a filename already staged on
    the printer, including in a subdirectory (see list_gcode_files; no upload). A bare name that
    also exists as a local file in this server's working directory is treated as local and
    uploaded; the preview's upload_needed / overwrites_existing fields show which. TWO-PHASE:
    the first call returns a preview and a confirm_id, and changes nothing; ask the user, then call
    again with the same arguments and that confirm_id. Refused unless Klipper is ready and idle."""
    try:
        local = Path(path)
        is_local = local.exists() and local.is_file()
        filename = local.name if is_local else Path(path).name
        if is_local and local.suffix.lower() not in _GCODE_SUFFIXES:
            return {"error": "not_gcode", "path": path}
        async with _client() as c:
            _, st = await _ready_and_status(c)
            if st["job"]["state"] in ("printing", "paused"):
                return {"error": "printer_busy", "current": _job_preview(st)}
            on_pi = {f.get("path") for f in await c.files_list("gcodes")}
            if not is_local:
                if path not in on_pi:
                    return {"error": "file_not_found", "path": path,
                            "hint": "not a local file and not on the printer; see list_gcode_files"}
                filename = path
            overwrites_existing = is_local and filename in on_pi
            preview = {"filename": filename, "upload_needed": is_local,
                       "overwrites_existing": overwrites_existing,
                       "size_bytes": local.stat().st_size if is_local else None,
                       "klippy_state": st["klippy"]["state"], "job_state": st["job"]["state"]}
            # Bound to the file as previewed: a local file that changed since needs a new preview.
            stat = local.stat() if is_local else None
            if ask := gate.confirm("start_print", preview,
                                   [filename, is_local, stat and [stat.st_size, stat.st_mtime_ns]], confirm_id):
                return ask
            if is_local:
                try:
                    await c.upload_gcode(str(local), filename)
                except NoReply as e:
                    # The upload may have finished on the printer. Say what is there; don't start.
                    there = filename in {f.get("path") for f in await c.files_list("gcodes")}
                    return {**_err(e), "filename": filename, "file_on_printer": there, "started": False,
                            "next": "Nothing was started. If file_on_printer is true, start_print can start it by name."}
            try:
                await c.print_start(filename)
            except NoReply as e:
                st = summarize_status(await c.objects_query(STATUS_OBJECTS))
                return {**_err(e), "filename": filename, "uploaded": is_local,
                        "started": st["job"]["state"] in ("printing", "paused"), "job": _job_preview(st)}
            except ApiError as e:
                if not is_local:
                    raise
                return {"error": str(e), "uploaded": True, "filename": filename}
        return {"ok": True, "action": "start_print", "filename": filename, "uploaded": is_local,
                "overwrites_existing": overwrites_existing}
    except (PrinterNotReady, ApiError) as e:
        return _err(e)


@mcp.tool()
async def wait_until_idle(timeout_s: float = 120) -> dict:
    """Wait until Klipper has finished the commands it is running (homing, a calibration macro,
    a command whose reply was lost), then return the status and the last console lines. Doesn't wait
    for a print to end: a print keeps Klipper busy for hours, so this returns at once when one is
    running. It also returns at once when Klipper is not ready (shut down, error): idle is then
    false and `note` says why. Read-only."""
    try:
        deadline = time.monotonic() + max(1.0, min(timeout_s, 600))
        async with _client() as c:
            while True:
                st = summarize_status(await c.objects_query(STATUS_OBJECTS))
                printing = st["job"]["state"] in ("printing", "paused")
                ready = st["klippy"]["state"] == "ready"
                if printing or not ready or not st["busy"] or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(1.0)
            console = await c.gcode_store(10)
        out = {"idle": ready and not st["busy"], "print_running": printing, "klippy_state": st["klippy"]["state"],
               "status": st, "console": [_console_line(e) for e in console]}
        if not ready:
            out["note"] = (f"Klipper is {st['klippy']['state']}, not ready: {st['klippy']['message']} "
                           "Nothing runs until it is ready again (firmware_restart, after fixing the cause).")
        return out
    except ApiError as e:
        return _err(e)


def _console_line(e: dict) -> str:
    # gcode_store entries: {"message", "time", "type": "command" | "response"}. Commands get a "> ".
    return ("> " if e.get("type") == "command" else "") + str(e.get("message", ""))


@mcp.tool()
async def get_console(count: int = 50) -> dict:
    """The printer's console, oldest first: the commands sent to Klipper ("> " in front) and what
    it answered, the way Mainsail or Fluidd show it. Use it to see why a macro failed or what a
    command printed. Read-only."""
    try:
        async with _client() as c:
            lines = [_console_line(e) for e in await c.gcode_store(max(1, min(count, 500)))]
        return {"count": len(lines), "lines": lines}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def get_bed_mesh() -> dict:
    """The bed mesh Klipper is using now: profile name, the probed grid (rows front to back, values in
    mm) and its lowest point, highest point and spread. A spread over about 0.3 mm points at a warped
    or badly trammed bed. Read-only."""
    try:
        async with _client() as c:
            mesh = (await c.objects_query(["bed_mesh"])).get("bed_mesh") or {}
        grid = mesh.get("probed_matrix") or []
        flat = [float(v) for row in grid for v in row]
        if not flat or flat == [0.0]:
            return {"loaded": False, "profile": mesh.get("profile_name") or None,
                    "profiles": sorted((mesh.get("profiles") or {}).keys()),
                    "note": "No mesh is loaded. Load one with BED_MESH_PROFILE LOAD=<name> or probe with BED_MESH_CALIBRATE."}
        return {"loaded": True, "profile": mesh.get("profile_name") or None,
                "profiles": sorted((mesh.get("profiles") or {}).keys()),
                "mesh_min": mesh.get("mesh_min"), "mesh_max": mesh.get("mesh_max"),
                "lowest_mm": round(min(flat), 3), "highest_mm": round(max(flat), 3),
                "spread_mm": round(max(flat) - min(flat), 3),
                "probed_matrix": [[round(float(v), 3) for v in row] for row in grid]}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def get_power_devices() -> dict:
    """The power devices Moonraker controls (smart plugs, relays, GPIO), each with its state.
    Read-only: this never switches one."""
    try:
        async with _client() as c:
            devs = await c.power_devices()
        return {"count": len(devs), "devices": [{"name": d.get("device"), "state": d.get("status"),
                                                 "type": d.get("type"),
                                                 "locked_while_printing": d.get("locked_while_printing")}
                                                for d in devs]}
    except NotFound:
        return {"count": 0, "devices": [], "note": "Moonraker has no [power] section configured."}
    except ApiError as e:
        return _err(e)


# Object kinds get_printer_sensors reports. Klipper names each one "<kind> <name>", or just <kind>.
_SENSOR_KINDS = ("extruder", "heater_bed", "heater_generic", "temperature_sensor", "temperature_fan",
                 "fan", "heater_fan", "controller_fan", "fan_generic", "filament_switch_sensor",
                 "filament_motion_sensor", "tmc2240")  # the TMC2240 is the driver that reports its temperature


def _sensor_entry(st: dict) -> dict:
    out: dict = {}
    if "temperature" in st:
        out["temp_c"] = _r(st.get("temperature"), 1)
    if st.get("target") is not None:
        out["target_c"] = _r(st["target"], 1)
    if "power" in st:
        out["power_percent"] = None if st["power"] is None else int(round(float(st["power"]) * 100))
    if "speed" in st:
        out["speed_percent"] = None if st["speed"] is None else int(round(float(st["speed"]) * 100))
    if st.get("rpm") is not None:
        out["rpm"] = int(st["rpm"])
    if "filament_detected" in st:
        out["filament_detected"] = st["filament_detected"]
        out["enabled"] = st.get("enabled")
    return out


@mcp.tool()
async def get_printer_sensors() -> dict:
    """Every heater, temperature sensor, fan and filament sensor Klipper knows, by its config name:
    temperature and target, heater power, fan speed and rpm, whether a filament sensor sees filament.
    Wider than get_printer_status, for chamber, MCU and driver temperatures. Read-only."""
    try:
        async with _client() as c:
            names = [n for n in await c.objects_list() if n.split(" ", 1)[0] in _SENSOR_KINDS]
            st = await c.objects_query([quote(n) for n in names]) if names else {}
        return {"sensors": {n: _sensor_entry(st.get(n) or {}) for n in names}}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def query_objects(names: list[str] | None = None) -> dict:
    """Raw Klipper object state, as Moonraker gives it, for anything the other tools don't cover
    (a macro's variables as 'gcode_macro NAME', 'probe', 'exclude_object', ...). With no names it
    lists the objects this printer has. Read-only."""
    try:
        async with _client() as c:
            if not names:
                return {"objects": await c.objects_list()}
            return {"status": await c.objects_query([quote(n) for n in names])}
    except ApiError as e:
        return _err(e)


def _snapshot_url(base: str, cam: dict) -> str | None:
    url = (cam.get("snapshot_url") or "").strip()
    if not url:
        return None
    if url.startswith("/"):
        # Relative to the web interface, which normally runs on the same host on the default port.
        parts = urlsplit(base)
        return f"{parts.scheme}://{parts.hostname}{url}"
    return url


@mcp.tool()
async def get_camera_snapshot(camera: str | None = None):
    """A still image from a printer camera that Moonraker knows (the webcams set up in Mainsail,
    Fluidd or moonraker.conf). camera: its name; the first enabled one by default. Use it to look
    at a print in progress or the bed before starting. Read-only."""
    try:
        async with _client() as c:
            cams = [w for w in await c.webcams() if w.get("enabled", True)]
            if not cams:
                return {"error": "no_camera", "detail": "Moonraker lists no enabled webcam."}
            cam = next((w for w in cams if w.get("name") == camera), None) if camera else cams[0]
            if cam is None:
                return {"error": "unknown_camera", "cameras": [w.get("name") for w in cams]}
            url = _snapshot_url(c.base_url, cam)
            if not url:
                return {"error": "no_snapshot_url", "camera": cam.get("name"),
                        "detail": "This camera only has a stream URL, no snapshot URL."}
            data, ctype = await c.fetch_url(url)
        fmt = "png" if "png" in ctype else "jpeg"
        return Image(data=data, format=fmt)
    except ApiError as e:
        return _err(e)


# Config files: write only text files under Moonraker's 'config' root. Each write first copies the
# old file next to it, so a bad edit can be put back by hand.
_CONFIG_SUFFIXES = {".cfg", ".conf", ".json", ".txt", ".ini", ".yaml", ".yml"}


def _config_path_ok(path: str) -> str | None:
    if not path or path.startswith("/") or ".." in Path(path).parts:
        return "path must be relative to the config folder, without '..'"
    if Path(path).suffix.lower() not in _CONFIG_SUFFIXES:
        return f"only text config files ({', '.join(sorted(_CONFIG_SUFFIXES))})"
    return None


@mcp.tool()
async def list_config_files() -> dict:
    """The files in the printer's config folder (printer.cfg, its includes, moonraker.conf, ...),
    with size and time changed. Read-only."""
    try:
        async with _client() as c:
            files = await c.files_list("config")
        files = sorted(files, key=lambda f: f.get("path", ""))
        return {"count": len(files), "files": [{"path": f.get("path"), "size": f.get("size"),
                                                 "modified": f.get("modified")} for f in files]}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def read_config_file(path: str) -> dict:
    """The text of one file in the printer's config folder, e.g. 'printer.cfg'. Read-only."""
    if bad := _config_path_ok(path):
        return {"error": bad}
    try:
        async with _client() as c:
            return {"path": path, "text": await c.file_text("config", path)}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def write_config_file(path: str, text: str, confirm_id: str | None = None) -> dict:
    """Replace the text of a file in the printer's config folder. Before writing it copies the old
    file to '<path>.<time>.bak' in the same folder. Klipper only reads the new text at its next
    restart: this tool doesn't restart it (use firmware_restart, or send RESTART). A new file is
    written as is.
    TWO-PHASE: the first call returns a preview (a diff against the current file) and a confirm_id,
    and changes nothing; ask the user, then call again with the same arguments and that confirm_id."""
    if bad := _config_path_ok(path):
        return {"error": bad}
    try:
        async with _client() as c:
            try:
                old = await c.file_text("config", path)
            except NotFound:
                old = None
            diff = "".join(difflib.unified_diff((old or "").splitlines(keepends=True),
                                                text.splitlines(keepends=True),
                                                fromfile=f"{path} (now)", tofile=f"{path} (new)"))
            # Bound to the new text and to the file as it was when the diff was shown.
            if ask := gate.confirm("write_config_file", {"path": path, "new_file": old is None,
                                                         "diff": diff or "(no change)"},
                                   [path, text, old], confirm_id):
                return ask
            if old == text:
                return {"ok": True, "action": "write_config_file", "path": path, "changed": False}
            backup = None
            if old is not None:
                backup = f"{path}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
                await c.file_copy(f"config/{path}", f"config/{backup}")
            await c.upload_text("config", path, text)
        return {"ok": True, "action": "write_config_file", "path": path, "changed": True, "backup": backup,
                "note": "Klipper uses the new text after its next restart."}
    except ApiError as e:
        return _err(e)


@mcp.tool()
async def record_verdict(verdict: str, gcode_filename: str | None = None) -> dict:
    """Attach your quality judgement to a finished print in the shared outcome memory, e.g. 'warped',
    'stringing', 'clean', 'layer shift at 40%'. Defaults to the most recently finished print;
    pass gcode_filename to target another. This is what lets the slicer learn from real results.
    The verdict is also kept in Moonraker's database, so orcaslicer-mcp on another computer picks it
    up; `on_printer` says whether that copy was written."""
    row = outcomes.set_verdict(verdict, gcode_filename)
    if row.get("job_id"):
        try:
            async with _client() as c:
                await c.store_verdict(row["job_id"], row["human_verdict"])
            row["on_printer"] = True
        except ApiError:
            row["on_printer"] = False
    return row


_TOOL_ANNOTATIONS: dict[str, tuple[str, bool, bool]] = {
    # name: (title, read_only, destructive)
    "get_printer_status": ("Get live printer status", True, False),
    "get_printer_info": ("Get Klipper host info", True, False),
    "list_print_history": ("List print history", True, False),
    "list_gcode_files": ("List G-code files on printer", True, False),
    "set_temperature": ("Set heater temperature", False, True),
    "pause_print": ("Pause print", False, True),
    "resume_print": ("Resume print", False, True),
    "cancel_print": ("Cancel print", False, True),
    "tune_live": ("Live-tune PA / Z / flow / fan", False, True),
    "send_gcode": ("Send raw G-code", False, True),
    "firmware_restart": ("Firmware restart", False, True),
    "emergency_stop": ("Emergency stop", False, True),
    "start_print": ("Start print (upload + start)", False, True),
    "record_verdict": ("Record print verdict", False, False),
    "wait_until_idle": ("Wait until Klipper is idle", True, False),
    "get_console": ("Get printer console", True, False),
    "get_bed_mesh": ("Get bed mesh", True, False),
    "get_power_devices": ("List power devices", True, False),
    "get_printer_sensors": ("Get all sensors", True, False),
    "query_objects": ("Query Klipper objects", True, False),
    "get_camera_snapshot": ("Get camera snapshot", True, False),
    "list_config_files": ("List config files", True, False),
    "read_config_file": ("Read config file", True, False),
    "write_config_file": ("Write config file (with backup)", False, True),
}


def _apply_annotations() -> None:
    for name, tool in mcp._tool_manager._tools.items():
        title, read_only, destructive = _TOOL_ANNOTATIONS[name]
        tool.annotations = ToolAnnotations(title=title, readOnlyHint=read_only,
                                           destructiveHint=None if read_only else destructive)


_apply_annotations()

# Operator switch: with KLIPPER_MCP_READ_ONLY set, the tools that change the printer are never
# registered, so no client can call or even see them. emergency_stop stays (stopping is always
# allowed) and so does record_verdict (it writes a note to the outcome store and to Moonraker's database, and moves nothing).
_KEPT_WHEN_READ_ONLY = {"emergency_stop", "record_verdict"}

if os.environ.get("KLIPPER_MCP_READ_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}:
    for _name, (_, _read_only, _) in _TOOL_ANNOTATIONS.items():
        if not _read_only and _name not in _KEPT_WHEN_READ_ONLY:
            mcp.remove_tool(_name)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
