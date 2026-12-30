import pytest
from klipper_mcp import gate
from klipper_mcp.errors import Refused, PrinterNotReady


def test_confirm_first_call_returns_a_preview_and_an_id():
    out = gate.confirm("set_temperature", {"heater": "extruder", "target": 210}, "M104 S210", None)
    assert out["confirm_required"] is True and out["action"] == "set_temperature"
    assert out["preview"]["target"] == 210 and len(out["confirm_id"]) == 8
    assert "confirm_id" in out["how"]
    assert gate.confirm("set_temperature", {}, "M104 S210", out["confirm_id"]) is None


def test_confirm_id_expires(monkeypatch):
    cid = gate.confirm("x", {}, None, None)["confirm_id"]
    now = gate.time.monotonic()
    monkeypatch.setattr(gate.time, "monotonic", lambda: now + gate.CONFIRM_TTL_S + 1)
    with pytest.raises(Refused, match="expired"):
        gate.confirm("x", {}, None, cid)
    # Expired ids are dropped when the next one is issued.
    gate.confirm("x", {}, None, None)
    assert cid not in gate._PENDING and len(gate._PENDING) == 1


def test_bounds_refuse_and_allow():
    gate.check_bounds(extruder_c=300, bed_c=110, pressure_advance=0.05, z_offset=-0.1, flow_percent=95, fan_percent=100)
    for bad in ({"extruder_c": 301}, {"bed_c": 111}, {"pressure_advance": 1.5}, {"z_offset": 2.5},
                {"flow_percent": 40}, {"fan_percent": 101}, {"extruder_c": -1}):
        with pytest.raises(Refused):
            gate.check_bounds(**bad)


def test_tune_gcode_lines():
    lines = gate.tune_gcode(pressure_advance=0.04, z_offset=-0.05, flow_percent=97, fan_percent=50)
    assert lines == ["SET_PRESSURE_ADVANCE ADVANCE=0.04", "SET_GCODE_OFFSET Z=-0.05 MOVE=1",
                     "M221 S97", "M106 S128"]
    assert gate.tune_gcode() == []


def test_require_ready():
    gate.require_ready({"state": "ready"})
    with pytest.raises(PrinterNotReady, match="shutdown"):
        gate.require_ready({"state": "shutdown", "state_message": "Lost communication with MCU"})
