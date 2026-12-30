import httpx, respx
import klipper_mcp.server as srv
from conftest import confirmed

B = "http://x:7125"
READY = {"result": {"state": "ready", "state_message": "Printer is ready"}}
SHUT = {"result": {"state": "shutdown", "state_message": "Lost communication with MCU 'mcu'"}}
STATUS = {"result": {"status": {"webhooks": {"state": "ready"}, "extruder": {"temperature": 25.0, "target": 0.0},
                                "heater_bed": {"temperature": 24.0, "target": 0.0},
                                "print_stats": {"state": "printing", "filename": "a.gcode"},
                                "display_status": {"progress": 0.4}}}}


def _env(m):
    m.setenv("MOONRAKER_URL", B); m.setenv("MOONRAKER_FALLBACK_URL", "")


def _mock_reads():
    respx.get(f"{B}/printer/info").mock(return_value=httpx.Response(200, json=READY))
    respx.get(f"{B}/printer/objects/list").mock(return_value=httpx.Response(200, json={"result": {
        "objects": ["webhooks", "gcode_macro PRINT_START", "gcode_macro G28"]}}))
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json=STATUS))


@respx.mock
async def test_set_temperature_without_confirm_previews_and_sends_nothing(monkeypatch):
    _env(monkeypatch); _mock_reads()
    script = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    out = await srv.set_temperature("extruder", 210)
    assert out["confirm_required"] is True
    assert out["preview"]["gcode"] == "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=210"
    assert out["preview"]["current_c"] == 25.0
    assert not script.called


@respx.mock
async def test_set_temperature_confirm_sends_gcode(monkeypatch):
    _env(monkeypatch); _mock_reads()
    script = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    out = await confirmed(srv.set_temperature, "bed", 60)
    assert out["ok"] is True
    assert script.calls.last.request.url.params["script"] == "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=60"


@respx.mock
async def test_set_temperature_refuses_above_ceiling_even_with_confirm(monkeypatch):
    _env(monkeypatch); _mock_reads()
    script = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    out = await confirmed(srv.set_temperature, "extruder", 320)
    assert "refused" in out["error"] and not script.called


@respx.mock
async def test_control_refused_when_not_ready(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/printer/info").mock(return_value=httpx.Response(200, json=SHUT))
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json=STATUS))
    pause = respx.post(f"{B}/printer/print/pause").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    out = await confirmed(srv.pause_print)
    assert "not 'ready'" in out["error"] and not pause.called


@respx.mock
async def test_pause_resume_cancel_confirm_paths(monkeypatch):
    _env(monkeypatch); _mock_reads()
    routes = {n: respx.post(f"{B}/printer/print/{n}").mock(return_value=httpx.Response(200, json={"result": "ok"}))
              for n in ("pause", "resume", "cancel")}

    prev_pause = await srv.pause_print()
    assert prev_pause["confirm_required"] and not any(r.called for r in routes.values())

    prev_resume = await srv.resume_print()
    assert prev_resume["confirm_required"] and not any(r.called for r in routes.values())

    prev = await srv.cancel_print()
    assert prev["confirm_required"] and prev["preview"]["filename"] == "a.gcode" and prev["preview"]["progress_percent"] == 40
    assert not any(r.called for r in routes.values())

    assert (await confirmed(srv.pause_print))["ok"] and routes["pause"].called
    assert (await confirmed(srv.resume_print))["ok"] and routes["resume"].called
    assert (await confirmed(srv.cancel_print))["ok"] and routes["cancel"].called


@respx.mock
async def test_emergency_stop_has_no_confirm_parameter(monkeypatch):
    import inspect
    assert not inspect.signature(srv.emergency_stop).parameters


@respx.mock
async def test_tune_live_preview_lists_gcode_and_confirm_sends_each_line(monkeypatch):
    _env(monkeypatch); _mock_reads()
    script = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    prev = await srv.tune_live(pressure_advance=0.04, fan_percent=50)
    assert prev["preview"]["gcode"] == ["SET_PRESSURE_ADVANCE ADVANCE=0.04", "M106 S128"]
    assert not script.called
    out = await confirmed(srv.tune_live, pressure_advance=0.04, fan_percent=50)
    assert out["ok"] and script.call_count == 2
    assert (await srv.tune_live())["error"] == "nothing_to_tune"
    assert "refused" in (await confirmed(srv.tune_live, z_offset=5))["error"]


@respx.mock
async def test_tune_live_reports_partial_progress_on_failure(monkeypatch):
    _env(monkeypatch); _mock_reads()
    first_line = "SET_PRESSURE_ADVANCE ADVANCE=0.04"
    second_line = "M106 S128"
    respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(side_effect=[
        httpx.Response(200, json={"result": "ok"}),
        httpx.Response(500, json={"error": {"code": 500, "message": "boom"}}),
    ])
    out = await confirmed(srv.tune_live, pressure_advance=0.04, fan_percent=50)
    assert out["sent"] == [first_line]
    assert out["not_sent"] == [second_line]


@respx.mock
async def test_send_gcode_preview_sends_nothing(monkeypatch):
    _env(monkeypatch); _mock_reads()
    script = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    prev = await srv.send_gcode("M117 hi")
    assert prev["confirm_required"] is True
    assert prev["preview"]["gcode"] == "M117 hi"
    assert not script.called
    out = await confirmed(srv.send_gcode, "M117 hi")
    assert out["ok"] is True
    assert script.calls.last.request.url.params["script"] == "M117 hi"


@respx.mock
async def test_send_gcode_and_firmware_restart_and_emergency_stop(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{B}/printer/info").mock(return_value=httpx.Response(200, json=SHUT))
    script = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    fr = respx.post(f"{B}/printer/firmware_restart").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    es = respx.post(f"{B}/printer/emergency_stop").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    # send_gcode needs ready -> refused while shutdown
    assert "not 'ready'" in (await confirmed(srv.send_gcode, "M117 hi"))["error"] and not script.called
    # firmware_restart is the fix for shutdown, so it must NOT require ready; still two-phase
    prev = await srv.firmware_restart()
    assert prev["confirm_required"] and "MCU" in prev["preview"]["klippy_message"]
    assert not fr.called
    assert (await confirmed(srv.firmware_restart))["ok"] and fr.called
    # emergency_stop acts immediately, no confirm parameter
    assert (await srv.emergency_stop())["ok"] and es.called


def _script_route():
    return respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(return_value=httpx.Response(200, json={"result": "ok"}))


@respx.mock
async def test_a_tool_never_acts_on_its_first_call_whatever_is_passed_as_the_id(monkeypatch):
    _env(monkeypatch); _mock_reads(); script = _script_route()
    for guess in ("true", "yes", "00000000"):
        assert "refused" in (await srv.send_gcode("M117 hi", confirm_id=guess))["error"]
    assert not script.called


@respx.mock
async def test_confirm_id_works_once_and_only_for_the_previewed_action(monkeypatch):
    _env(monkeypatch); _mock_reads(); script = _script_route()
    cid = (await srv.set_temperature("extruder", 200))["confirm_id"]
    # The same id with a different target is refused, and that use spends it.
    assert "different action" in (await srv.set_temperature("extruder", 250, confirm_id=cid))["error"]
    assert "refused" in (await srv.set_temperature("extruder", 200, confirm_id=cid))["error"]
    assert not script.called
    cid = (await srv.set_temperature("extruder", 200))["confirm_id"]
    assert (await srv.set_temperature("extruder", 200, confirm_id=cid))["ok"]
    assert "refused" in (await srv.set_temperature("extruder", 200, confirm_id=cid))["error"]
    assert script.call_count == 1


@respx.mock
async def test_confirm_id_from_one_tool_does_not_work_on_another(monkeypatch):
    _env(monkeypatch); _mock_reads()
    cancel = respx.post(f"{B}/printer/print/cancel").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    cid = (await srv.pause_print())["confirm_id"]
    assert "different action" in (await srv.cancel_print(confirm_id=cid))["error"] and not cancel.called


@respx.mock
async def test_cancel_approved_for_one_job_does_not_cancel_another(monkeypatch):
    _env(monkeypatch); _mock_reads()
    cancel = respx.post(f"{B}/printer/print/cancel").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    cid = (await srv.cancel_print())["confirm_id"]
    other = {"result": {"status": {**STATUS["result"]["status"], "print_stats": {"state": "printing", "filename": "b.gcode"}}}}
    respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(return_value=httpx.Response(200, json=other))
    assert "refused" in (await srv.cancel_print(confirm_id=cid))["error"] and not cancel.called


@respx.mock
async def test_send_gcode_refuses_values_past_the_limits_of_the_named_tools(monkeypatch):
    _env(monkeypatch); _mock_reads(); script = _script_route()
    for bad in ("M104 S400", "m109s301", "N5 M140 S120", "M190 S111", "G28\nM104 S350 ; hot",
                "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=301",
                "set_heater_temperature heater=heater_bed target=150",
                "PID_CALIBRATE HEATER=extruder1 TARGET=320", "SET_PRESSURE_ADVANCE ADVANCE=2",
                "SET_GCODE_OFFSET Z=5", "SET_GCODE_OFFSET Z_ADJUST=-3 MOVE=1", "M221 S300",
                "M104 T1 S 400", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=hot"):
        out = await srv.send_gcode(bad)
        assert "refused" in out["error"], bad
    assert "line 2" in (await srv.send_gcode("G28\nM104 S350"))["error"]
    assert not script.called


@respx.mock
async def test_send_gcode_preview_names_what_each_risky_line_does(monkeypatch):
    _env(monkeypatch); _mock_reads(); _script_route()
    prev = await srv.send_gcode("M104 S210\nG28\nPRINT_START BED=60\nSAVE_CONFIG\nM117 hi ; SAVE_CONFIG\n"
                                "SET_HEATER_TEMPERATURE HEATER=chamber TARGET=60")
    checks = {(c["line"], c["level"]) for c in prev["preview"]["checks"]}
    assert checks == {("M104 S210", "caution"), ("G28", "caution"), ("PRINT_START BED=60", "caution"),
                      ("SAVE_CONFIG", "danger"), ("SET_HEATER_TEMPERATURE HEATER=chamber TARGET=60", "caution")}
    notes = [c["note"] for c in prev["preview"]["checks"]]
    assert any("macro PRINT_START" in n for n in notes) and any("macro G28" in n for n in notes)
    assert any("max_temp" in n for n in notes)
    # Turning a heater off or sending plain text needs no note.
    assert (await srv.send_gcode("M104 S0\nM117 hi"))["preview"]["checks"] == []
