"""wait_until_idle, the extra read tools, config file writes, and lost replies on commands."""
import httpx, respx
import klipper_mcp.server as srv
from conftest import confirmed
from mcp.server.mcpserver import Image

B = "http://x:7125"
READY = {"result": {"state": "ready", "state_message": "Printer is ready"}}


def _status(**objs):
    base = {"webhooks": {"state": "ready"}, "print_stats": {"state": "standby", "filename": ""}}
    return {"result": {"status": {**base, **objs}}}


def _env(m):
    m.setenv("MOONRAKER_URL", B); m.setenv("MOONRAKER_FALLBACK_URL", "")


@respx.mock
async def test_send_gcode_with_lost_reply_says_sent_and_not_to_resend(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/printer/info").mock(return_value=httpx.Response(200, json=READY))
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json=_status()))
    respx.get(f"{B}/printer/objects/list").mock(return_value=httpx.Response(200, json={"result": {"objects": []}}))
    respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(side_effect=httpx.ReadTimeout("slow"))
    out = await confirmed(srv.send_gcode, "G28")
    assert out["sent_no_reply"] is True and "again" in out["next"]


@respx.mock
async def test_start_print_lost_start_reply_reports_whether_it_started(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/printer/info").mock(return_value=httpx.Response(200, json=READY))
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(side_effect=[
        httpx.Response(200, json=_status()), httpx.Response(200, json=_status()),
        httpx.Response(200, json=_status(print_stats={"state": "printing", "filename": "onpi.gcode"}))])
    respx.get(url__regex=rf"{B}/server/files/list.*").mock(return_value=httpx.Response(
        200, json={"result": [{"path": "onpi.gcode"}]}))
    respx.post(url__regex=rf"{B}/printer/print/start.*").mock(side_effect=httpx.ReadTimeout("slow"))
    out = await confirmed(srv.start_print, "onpi.gcode")
    assert out["sent_no_reply"] is True and out["started"] is True


@respx.mock
async def test_set_temperature_takes_a_second_extruder_and_refuses_a_missing_one(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/printer/info").mock(return_value=httpx.Response(200, json=READY))
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json=_status(
        extruder={"temperature": 25.0, "target": 0.0}, extruder1={"temperature": 26.0, "target": 0.0})))
    prev = await srv.set_temperature("extruder1", 200)
    assert prev["preview"]["gcode"] == "SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=200"
    assert prev["preview"]["current_c"] == 26.0
    out = await srv.set_temperature("extruder3", 200)
    assert "no 'extruder3'" in out["error"] and out["extruders"] == ["extruder", "extruder1"]


@respx.mock
async def test_wait_until_idle_polls_until_klipper_is_idle(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setattr(srv.asyncio, "sleep", lambda s: _noop())
    q = respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(side_effect=[
        httpx.Response(200, json=_status(idle_timeout={"state": "Printing"})),
        httpx.Response(200, json=_status(idle_timeout={"state": "Ready"}))])
    respx.get(url__regex=rf"{B}/server/gcode_store.*").mock(return_value=httpx.Response(200, json={"result": {
        "gcode_store": [{"message": "G28", "type": "command"}, {"message": "ok", "type": "response"}]}}))
    out = await srv.wait_until_idle(30)
    assert out["idle"] is True and q.call_count == 2
    assert out["console"] == ["> G28", "ok"]


@respx.mock
async def test_wait_until_idle_returns_at_once_during_a_print(monkeypatch):
    _env(monkeypatch)
    q = respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json=_status(
        idle_timeout={"state": "Printing"}, print_stats={"state": "printing", "filename": "a.gcode"})))
    respx.get(url__regex=rf"{B}/server/gcode_store.*").mock(return_value=httpx.Response(200, json={"result": {"gcode_store": []}}))
    out = await srv.wait_until_idle(30)
    assert out["print_running"] is True and out["idle"] is False and q.call_count == 1


async def _noop():
    return None


@respx.mock
async def test_bed_mesh_reports_spread(monkeypatch):
    _env(monkeypatch)
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json=_status(
        bed_mesh={"profile_name": "default", "profiles": {"default": {}},
                  "probed_matrix": [[0.1, -0.05], [0.0, 0.2]], "mesh_min": [10, 10], "mesh_max": [200, 200]})))
    out = await srv.get_bed_mesh()
    assert out["loaded"] and out["spread_mm"] == 0.25 and out["lowest_mm"] == -0.05


@respx.mock
async def test_power_devices_when_none_are_configured(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/machine/device_power/devices").mock(return_value=httpx.Response(
        404, json={"error": {"code": 404, "message": "Not Found"}}))
    out = await srv.get_power_devices()
    assert out["count"] == 0 and "[power]" in out["note"]


@respx.mock
async def test_printer_sensors_query_named_objects_url_encoded(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/printer/objects/list").mock(return_value=httpx.Response(200, json={"result": {
        "objects": ["webhooks", "extruder", "temperature_sensor chamber", "heater_fan hotend_fan",
                    "filament_switch_sensor runout"]}}))
    q = respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json={"result": {"status": {
        "extruder": {"temperature": 200.04, "target": 200.0, "power": 0.4},
        "temperature_sensor chamber": {"temperature": 35.26},
        "heater_fan hotend_fan": {"speed": 1.0, "rpm": None},
        "filament_switch_sensor runout": {"filament_detected": True, "enabled": True}}}}))
    out = (await srv.get_printer_sensors())["sensors"]
    assert "webhooks" not in out
    assert out["extruder"] == {"temp_c": 200.0, "target_c": 200.0, "power_percent": 40}
    assert out["temperature_sensor chamber"] == {"temp_c": 35.3}
    assert out["filament_switch_sensor runout"]["filament_detected"] is True
    assert "temperature_sensor%20chamber" in str(q.calls.last.request.url)


@respx.mock
async def test_camera_snapshot_resolves_a_relative_url_on_the_printer_host(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/server/webcams/list").mock(return_value=httpx.Response(200, json={"result": {"webcams": [
        {"name": "off", "enabled": False, "snapshot_url": "/off"},
        {"name": "cam", "enabled": True, "snapshot_url": "/webcam/?action=snapshot"}]}}))
    snap = respx.get("http://x/webcam/?action=snapshot").mock(return_value=httpx.Response(
        200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"}))
    out = await srv.get_camera_snapshot()
    assert isinstance(out, Image) and snap.called


@respx.mock
async def test_write_config_file_previews_a_diff_then_backs_up_and_writes(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/server/files/config/printer.cfg").mock(return_value=httpx.Response(200, text="a\nb\n"))
    copy = respx.post(f"{B}/server/files/copy").mock(return_value=httpx.Response(200, json={"result": {}}))
    up = respx.post(f"{B}/server/files/upload").mock(return_value=httpx.Response(201, json={"result": {}}))
    prev = await srv.write_config_file("printer.cfg", "a\nc\n")
    assert prev["confirm_required"] and "-b" in prev["preview"]["diff"] and "+c" in prev["preview"]["diff"]
    assert not copy.called and not up.called
    out = await confirmed(srv.write_config_file, "printer.cfg", "a\nc\n")
    assert out["ok"] and out["backup"].startswith("printer.cfg.") and out["backup"].endswith(".bak")
    assert b"source=config%2Fprinter.cfg&" in copy.calls.last.request.content
    assert b'name="root"' in up.calls.last.request.content and b"a\nc\n" in up.calls.last.request.content


async def test_config_paths_outside_the_folder_or_binary_are_refused():
    assert "error" in await srv.read_config_file("../moonraker.db")
    assert "error" in await confirmed(srv.write_config_file, "printer.cfg.bin", "x")


@respx.mock
async def test_write_config_file_in_a_subfolder_uploads_with_the_folder_as_path(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/server/files/config/macros/park.cfg").mock(return_value=httpx.Response(
        404, json={"error": {"code": 404, "message": "not found"}}))
    up = respx.post(f"{B}/server/files/upload").mock(return_value=httpx.Response(201, json={"result": {}}))
    out = await confirmed(srv.write_config_file, "macros/park.cfg", "[gcode_macro PARK]\n")
    assert out["ok"] and out["backup"] is None
    body = up.calls.last.request.content
    assert b'filename="park.cfg"' in body and b"macros" in body


@respx.mock
async def test_wait_until_idle_is_not_idle_when_klipper_is_shut_down(monkeypatch):
    _env(monkeypatch)
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json={"result": {"status": {
        "webhooks": {"state": "shutdown", "state_message": "Lost communication with MCU 'mcu'"},
        "print_stats": {"state": "complete"}, "idle_timeout": {"state": "Idle"}}}}))
    respx.get(url__regex=rf"{B}/server/gcode_store.*").mock(return_value=httpx.Response(200, json={"result": {"gcode_store": []}}))
    out = await srv.wait_until_idle(30)
    assert out["idle"] is False and out["klippy_state"] == "shutdown" and "MCU" in out["note"]


@respx.mock
async def test_write_config_file_refuses_when_the_file_changed_after_the_preview(monkeypatch):
    _env(monkeypatch)
    read = respx.get(f"{B}/server/files/config/printer.cfg").mock(return_value=httpx.Response(200, text="a\nb\n"))
    up = respx.post(f"{B}/server/files/upload").mock(return_value=httpx.Response(201, json={"result": {}}))
    cid = (await srv.write_config_file("printer.cfg", "a\nc\n"))["confirm_id"]
    read.mock(return_value=httpx.Response(200, text="a\nb\nedited by hand\n"))
    out = await srv.write_config_file("printer.cfg", "a\nc\n", confirm_id=cid)
    assert "refused" in out["error"] and not up.called
