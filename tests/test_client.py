import httpx, respx, pytest
from klipper_mcp.client import MoonrakerClient
from klipper_mcp.config import Config
from klipper_mcp.errors import NotReachable, BadRequest, NoReply

B = "http://x:7125"
FB = "http://fb:7125"


def _cfg(fallback=None):
    return Config(base_url=B, fallback_url=fallback, timeout=5, printer_id="test-printer")


# Shape of a real Moonraker reply (trimmed); the values are invented.
OBJECTS = {"result": {"eventtime": 1.0, "status": {
    "extruder": {"temperature": 23.96, "target": 0.0, "pressure_advance": 0.045},
    "heater_bed": {"temperature": 22.6, "target": 0.0},
    "print_stats": {"filename": "bracket_PLA_25m.gcode", "state": "complete",
                    "print_duration": 1400.0, "total_duration": 1500.0, "filament_used": 4100.0},
}}}


@respx.mock
async def test_objects_query_unwraps_status_and_sends_objects_as_params():
    route = respx.get(url__regex=rf"{B}/printer/objects/query.*").mock(
        return_value=httpx.Response(200, json=OBJECTS))
    async with MoonrakerClient(_cfg()) as c:
        st = await c.objects_query(["extruder", "print_stats"])
    assert st["extruder"]["temperature"] == 23.96
    assert st["print_stats"]["state"] == "complete"
    url = str(route.calls.last.request.url)
    assert "extruder" in url and "print_stats" in url


@respx.mock
async def test_history_list_returns_jobs():
    respx.get(url__regex=rf"{B}/server/history/list.*").mock(return_value=httpx.Response(
        200, json={"result": {"count": 1, "jobs": [{"job_id": "00F0A2", "status": "completed"}]}}))
    async with MoonrakerClient(_cfg()) as c:
        jobs = await c.history_list(limit=5)
    assert jobs[0]["job_id"] == "00F0A2"


@respx.mock
async def test_files_list_and_print_start_and_gcode_script():
    respx.get(url__regex=rf"{B}/server/files/list.*").mock(return_value=httpx.Response(
        200, json={"result": [{"path": "a.gcode", "modified": 1.0, "size": 10}]}))
    start = respx.post(url__regex=rf"{B}/printer/print/start.*").mock(
        return_value=httpx.Response(200, json={"result": "ok"}))
    script = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(
        return_value=httpx.Response(200, json={"result": "ok"}))
    async with MoonrakerClient(_cfg()) as c:
        files = await c.files_list()
        assert files[0]["path"] == "a.gcode"
        assert await c.print_start("a.gcode") == "ok"
        assert await c.gcode_script("M117 hi") == "ok"
    assert "filename=a.gcode" in str(start.calls.last.request.url)
    assert "M117" in str(script.calls.last.request.url)


@respx.mock
async def test_upload_gcode_is_multipart_to_gcodes_root(tmp_path):
    p = tmp_path / "cube.gcode"
    p.write_text("G28\n")
    route = respx.post(f"{B}/server/files/upload").mock(return_value=httpx.Response(
        201, json={"result": {"item": {"path": "cube.gcode", "root": "gcodes"}, "print_started": False}}))
    async with MoonrakerClient(_cfg()) as c:
        out = await c.upload_gcode(str(p), "cube.gcode")
    assert out["item"]["path"] == "cube.gcode"
    body = route.calls.last.request.content
    assert b'name="file"' in body and b"cube.gcode" in body and b'name="root"' in body


@respx.mock
async def test_error_envelope_maps_to_badrequest():
    respx.post(url__regex=rf"{B}/printer/print/start.*").mock(return_value=httpx.Response(
        400, json={"error": {"code": 400, "message": "Unable to start print"}}))
    async with MoonrakerClient(_cfg()) as c:
        with pytest.raises(BadRequest, match="Unable to start print"):
            await c.print_start("a.gcode")


@respx.mock
async def test_falls_back_to_ip_when_primary_unreachable():
    respx.get(f"{B}/server/info").mock(side_effect=httpx.ConnectError("dns"))
    respx.get(f"{FB}/server/info").mock(return_value=httpx.Response(200, json={"result": {"klippy_state": "ready"}}))
    async with MoonrakerClient(_cfg(fallback=FB)) as c:
        info = await c.server_info()
        assert info["klippy_state"] == "ready"
        # subsequent calls stay on the fallback
        respx.get(f"{FB}/printer/info").mock(return_value=httpx.Response(200, json={"result": {"state": "ready"}}))
        assert (await c.printer_info())["state"] == "ready"


@respx.mock
async def test_unreachable_without_fallback_raises():
    respx.get(f"{B}/server/info").mock(side_effect=httpx.ConnectError("down"))
    async with MoonrakerClient(_cfg()) as c:
        with pytest.raises(NotReachable):
            await c.server_info()


@respx.mock
async def test_next_client_starts_on_the_url_that_last_answered():
    primary = respx.get(f"{B}/server/info").mock(side_effect=httpx.ConnectError("dns"))
    fb = respx.get(f"{FB}/server/info").mock(return_value=httpx.Response(200, json={"result": {"klippy_state": "ready"}}))
    async with MoonrakerClient(_cfg(fallback=FB)) as c:
        await c.server_info()
    assert primary.call_count == 1 and fb.call_count == 1
    # A brand-new client (every tool call builds one) must not re-pay the mDNS failure.
    async with MoonrakerClient(_cfg(fallback=FB)) as c2:
        assert c2.base_url == FB
        await c2.server_info()
    assert primary.call_count == 1 and fb.call_count == 2


@respx.mock
async def test_learned_url_is_forgotten_and_primary_retried_when_it_stops_answering():
    respx.get(f"{B}/server/info").mock(side_effect=httpx.ConnectError("dns"))
    respx.get(f"{FB}/server/info").mock(return_value=httpx.Response(200, json={"result": {"klippy_state": "ready"}}))
    async with MoonrakerClient(_cfg(fallback=FB)) as c:
        await c.server_info()
    # Now the IP changes hands: the fallback dies and mDNS is back.
    respx.get(f"{FB}/server/info").mock(side_effect=httpx.ConnectError("gone"))
    prim = respx.get(f"{B}/server/info").mock(return_value=httpx.Response(200, json={"result": {"klippy_state": "ready"}}))
    async with MoonrakerClient(_cfg(fallback=FB)) as c2:
        assert c2.base_url == FB
        assert (await c2.server_info())["klippy_state"] == "ready"
        assert c2.base_url == B
    assert prim.called
    async with MoonrakerClient(_cfg(fallback=FB)) as c3:
        assert c3.base_url == B


@respx.mock
async def test_both_urls_dead_raises_and_forgets():
    from klipper_mcp import client as mod
    respx.get(f"{B}/server/info").mock(side_effect=httpx.ConnectError("dns"))
    respx.get(f"{FB}/server/info").mock(side_effect=httpx.ConnectError("down"))
    async with MoonrakerClient(_cfg(fallback=FB)) as c:
        with pytest.raises(NotReachable):
            await c.server_info()
    assert mod._LEARNED == {}


def test_connect_timeout_is_applied_separately_from_read_timeout():
    cfg = Config(base_url=B, fallback_url=None, timeout=15, printer_id="test-printer", connect_timeout=2.5)
    c = MoonrakerClient(cfg)
    assert c._http.timeout.connect == 2.5 and c._http.timeout.read == 15


@respx.mock
async def test_upload_reads_the_file_off_the_event_loop(tmp_path, monkeypatch):
    import asyncio
    from klipper_mcp import client as mod
    calls = []
    real = asyncio.to_thread

    async def spy(fn, *a, **kw):
        calls.append(getattr(fn, "__name__", repr(fn)))
        return await real(fn, *a, **kw)
    monkeypatch.setattr(mod.asyncio, "to_thread", spy)
    p = tmp_path / "big.gcode"
    p.write_bytes(b"G1 X0\n" * 10_000)
    route = respx.post(f"{B}/server/files/upload").mock(return_value=httpx.Response(
        201, json={"result": {"item": {"path": "big.gcode", "root": "gcodes"}}}))
    async with MoonrakerClient(_cfg()) as c:
        out = await c.upload_gcode(str(p), "big.gcode")
    assert out["item"]["path"] == "big.gcode"
    assert calls, "file read must be handed to a worker thread, not done on the loop"
    assert b"G1 X0\n" * 10_000 in route.calls.last.request.content


@respx.mock
async def test_read_timeout_on_a_command_is_no_reply_and_never_resent_on_the_fallback():
    # A long macro holds Moonraker's reply past our timeout. Retrying on the fallback URL would
    # run it a second time.
    primary = respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(side_effect=httpx.ReadTimeout("slow"))
    fallback = respx.post(url__regex=rf"{FB}/printer/gcode/script.*").mock(
        return_value=httpx.Response(200, json={"result": "ok"}))
    async with MoonrakerClient(_cfg(fallback=FB)) as c:
        with pytest.raises(NoReply):
            await c.gcode_script("G28")
    assert primary.call_count == 1 and not fallback.called


@respx.mock
async def test_command_that_never_connected_still_fails_over():
    respx.post(url__regex=rf"{B}/printer/gcode/script.*").mock(side_effect=httpx.ConnectError("dns"))
    fallback = respx.post(url__regex=rf"{FB}/printer/gcode/script.*").mock(
        return_value=httpx.Response(200, json={"result": "ok"}))
    async with MoonrakerClient(_cfg(fallback=FB)) as c:
        assert await c.gcode_script("G28") == "ok"
    assert fallback.call_count == 1


@respx.mock
async def test_read_timeout_on_a_read_still_fails_over():
    respx.get(f"{B}/printer/info").mock(side_effect=httpx.ReadTimeout("slow"))
    respx.get(f"{FB}/printer/info").mock(return_value=httpx.Response(200, json={"result": {"state": "ready"}}))
    async with MoonrakerClient(_cfg(fallback=FB)) as c:
        assert (await c.printer_info())["state"] == "ready"


@respx.mock
async def test_file_text_returns_the_raw_file_and_quotes_the_path():
    route = respx.get(f"{B}/server/files/config/my%20macros.cfg").mock(
        return_value=httpx.Response(200, text="[gcode_macro HI]\n"))
    async with MoonrakerClient(_cfg()) as c:
        assert await c.file_text("config", "my macros.cfg") == "[gcode_macro HI]\n"
    assert route.called
