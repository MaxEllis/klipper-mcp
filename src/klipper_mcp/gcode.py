"""Read a raw G-code script the way Klipper reads it, apply the gate's limits to it and say what
each risky line does. send_gcode uses this so raw text meets the same limits as the named tools."""
from __future__ import annotations
import re
import shlex
from .errors import Refused
from .gate import check_bounds

# Klipper's own splitter (klippy/gcode.py, GCodeDispatch.args_r), so "m104s400" reads as it does there.
_ARGS = re.compile("([A-Z_]+|[A-Z*])")
_EXTRUDER = re.compile(r"extruder\d*")

_RESTART = "Restarts Klipper. A running print is lost."
_USE_TOOL = "Changes the print job. The named tool does this with its own checks."
# command: (level, note). "danger" can end a print or damage the machine; "caution" changes its state.
_NOTES = {
    "M112": ("danger", "Emergency stop: Klipper shuts down at once."),
    "RESTART": ("danger", _RESTART),
    "FIRMWARE_RESTART": ("danger", _RESTART),
    "SAVE_CONFIG": ("danger", "Rewrites printer.cfg with the pending calibration values, then restarts "
                              "Klipper. A running print is lost."),
    "SET_KINEMATIC_POSITION": ("danger", "Tells Klipper where the head is without homing. Later moves "
                                         "can run past the real limits."),
    "FORCE_MOVE": ("danger", "Moves one stepper with no limit checks."),
    "RUN_SHELL_COMMAND": ("danger", "Runs a program on the printer's computer."),
    "M18": ("caution", "Turns the motors off. The printer has to home again."),
    "M84": ("caution", "Turns the motors off. The printer has to home again."),
    "SET_STEPPER_ENABLE": ("caution", "Turns one motor on or off. Its position may be lost."),
    "SET_VELOCITY_LIMIT": ("caution", "Changes the speed and acceleration limits until the next restart."),
    "SDCARD_PRINT_FILE": ("caution", "Starts a print. start_print does this with its own checks."),
    "CANCEL_PRINT": ("caution", _USE_TOOL),
    "PAUSE": ("caution", _USE_TOOL),
    "RESUME": ("caution", _USE_TOOL),
    **{g: ("caution", "Moves the head.") for g in ("G0", "G1", "G2", "G3", "G28")},
}


def _parse(line: str) -> tuple[str, dict[str, str]]:
    """(command, params) for one line, the way Klipper's dispatcher reads it."""
    code = line.split(";", 1)[0].strip()
    parts = _ARGS.split(code.upper())
    cmd = "".join(parts[3:5] if "".join(parts[:2]) == "N" else parts[:3]).strip()
    cmd = cmd.split()[0] if cmd else ""
    if cmd[1:2].isdigit():  # traditional G-code: one letter per value
        return cmd, {parts[i]: parts[i + 1].strip() for i in range(1, len(parts), 2)}
    # Extended command: KEY=value pairs with shell-style quoting.
    rest = code[code.upper().find(cmd) + len(cmd):]
    try:
        lex = shlex.shlex(rest, posix=True)
        lex.whitespace_split = True
        lex.commenters = "#;"
        return cmd, {k.upper(): v for k, v in (arg.split("=", 1) for arg in lex)}
    except ValueError:
        raise Refused(f"can't read the line '{line.strip()}' (Klipper would reject it too); refused") from None


def _num(params: dict, key: str, line: str) -> float | None:
    if key not in params:
        return None
    try:
        return float(params[key])
    except ValueError:
        raise Refused(f"can't read {key} as a number in '{line.strip()}'; refused") from None


def _limits(cmd: str, p: dict, line: str) -> str | None:
    """Apply the gate's fixed limits to one line. Returns a note when the line heats something."""
    heats = None
    if cmd in ("M104", "M109"):
        heats = ("extruder_c", "the nozzle", _num(p, "S", line))
    elif cmd in ("M140", "M190"):
        heats = ("bed_c", "the bed", _num(p, "S", line))
    elif cmd in ("SET_HEATER_TEMPERATURE", "PID_CALIBRATE"):
        heater = p.get("HEATER", "").lower()
        kind = "bed_c" if heater == "heater_bed" else "extruder_c" if _EXTRUDER.fullmatch(heater) else None
        heats = (kind, heater or "a heater", _num(p, "TARGET", line))
    elif cmd == "SET_PRESSURE_ADVANCE":
        check_bounds(pressure_advance=_num(p, "ADVANCE", line))
    elif cmd == "SET_GCODE_OFFSET":
        check_bounds(z_offset=_num(p, "Z", line))
        check_bounds(z_offset=_num(p, "Z_ADJUST", line))
    elif cmd == "M221":
        check_bounds(flow_percent=_num(p, "S", line))
    if not heats or not heats[2]:
        return None
    kind, name, target = heats
    if kind is None:
        return f"Heats {name} to {target:g}C. Only the max_temp in printer.cfg limits this heater."
    check_bounds(**{kind: target})
    return f"Heats {name} to {target:g}C."


def review(script: str, macros: set[str] = frozenset()) -> list[dict]:
    """Check every line of a script. Raises Refused when a value is outside the gate's limits or a
    line can't be read. Returns one note for each line a person should look at before approving.
    macros: the names of the printer's own gcode_macro sections, upper case."""
    notes = []
    for n, line in enumerate(script.splitlines(), 1):
        cmd, params = _parse(line)
        if not cmd:
            continue
        try:
            heat = _limits(cmd, params, line)
        except Refused as e:
            raise Refused(f"line {n}: {e}") from None
        found = [("caution", heat)] if heat else []
        if cmd in _NOTES:
            found.append(_NOTES[cmd])
        if cmd in macros:
            found.append(("caution", f"Runs the macro {cmd} from the printer's config. "
                                     "These checks can't see inside it."))
        notes += [{"line": line.strip(), "level": level, "note": note} for level, note in found]
    return notes
