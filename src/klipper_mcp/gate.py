"""Server-enforced two-phase confirmation and hard bounds for every control tool.

Why server-side: an MCP client can run with permission prompts turned off, and then the destructive
tool annotations never reach a person. So the confirmation is enforced HERE: the first call of a
control tool returns a preview and a one-time confirm_id, and does nothing. Only a second call
that carries that id, for exactly the action that was previewed, acts. One action per id.
"""
from __future__ import annotations
import hashlib
import json
import secrets
import time
from .errors import Refused, PrinterNotReady

# Fixed ceilings and sane PA/offset/flow/fan ranges. Klipper's own max_temp still applies on top.
LIMITS = {"extruder_c": (0, 300), "bed_c": (0, 110), "pressure_advance": (0.0, 1.0),
          "z_offset": (-2.0, 2.0), "flow_percent": (50, 150), "fan_percent": (0, 100)}


CONFIRM_TTL_S = 600
# confirm_id -> (digest of the previewed action, time it stops being valid). In memory: a server
# restart drops every pending approval, which is the safe direction.
_PENDING: dict[str, tuple[str, float]] = {}


def _digest(action: str, what) -> str:
    return hashlib.sha256(json.dumps([action, what], sort_keys=True, default=str).encode()).hexdigest()


def confirm(action: str, preview: dict, what, confirm_id: str | None) -> dict | None:
    """The two phases of a control tool. `what` is everything that decides what the tool would do.

    Without confirm_id: store a one-time id for (action, what) and return the preview to show.
    With one: return None when it is the id issued for this same (action, what), so the caller may
    act. Otherwise raise Refused. An id is spent by any use, whether it matched or not."""
    now = time.monotonic()
    if not confirm_id:
        for k in [k for k, (_, expires) in _PENDING.items() if expires <= now]:
            del _PENDING[k]
        cid = secrets.token_hex(4)
        _PENDING[cid] = (_digest(action, what), now + CONFIRM_TTL_S)
        return {"confirm_required": True, "action": action, "preview": preview, "confirm_id": cid,
                "how": ("Nothing was changed. Show the user this exact preview, get their explicit go-ahead, "
                        "then call the same tool again with the same arguments and this confirm_id. "
                        f"The id works once, for this action only, for {CONFIRM_TTL_S // 60} minutes.")}
    digest, expires = _PENDING.pop(confirm_id, ("", 0.0))
    if expires <= now:
        raise Refused("unknown, used or expired confirm_id; refused. Call the tool without confirm_id "
                      "for a new preview.")
    if digest != _digest(action, what):
        raise Refused("this confirm_id was issued for a different action, or the printer or file changed "
                      "since the preview; refused. Call the tool without confirm_id for a new preview.")
    return None


def check_bounds(**kw) -> None:
    for name, val in kw.items():
        if val is None:
            continue
        lo, hi = LIMITS[name]
        if not (lo <= float(val) <= hi):
            raise Refused(f"{name}={val} is outside the allowed range {lo}..{hi}; refused")


def tune_gcode(pressure_advance=None, z_offset=None, flow_percent=None, fan_percent=None) -> list[str]:
    lines: list[str] = []
    if pressure_advance is not None:
        lines.append(f"SET_PRESSURE_ADVANCE ADVANCE={float(pressure_advance):g}")
    if z_offset is not None:
        lines.append(f"SET_GCODE_OFFSET Z={float(z_offset):g} MOVE=1")
    if flow_percent is not None:
        lines.append(f"M221 S{int(round(flow_percent))}")
    if fan_percent is not None:
        lines.append(f"M106 S{int(round(float(fan_percent) * 255 / 100))}")
    return lines


def require_ready(info: dict) -> None:
    state = info.get("state")
    if state != "ready":
        msg = (info.get("state_message") or "").strip().splitlines()
        raise PrinterNotReady(f"Klipper state is '{state}', not 'ready'. {msg[0] if msg else ''}".strip())
