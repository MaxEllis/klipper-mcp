import json
import httpx, respx
from klipper_mcp import capture, notify, outcomes as oc

JOB = {"job_id": "00F0A2", "filename": "cube.gcode", "status": "completed", "end_time": 200.0,
       "total_duration": 4320.0, "metadata": {}}
NTFY = notify.Ntfy("https://ntfy.example", "prints-abc")


def _store(monkeypatch, tmp_path, **job):
    monkeypatch.setenv("PRINT_OUTCOMES_DIR", str(tmp_path))
    return oc.record_outcome({**JOB, **job}, "test-printer")


def test_load_is_off_without_a_topic_address(monkeypatch):
    for value in (None, "", "https://ntfy.sh", "ntfy.sh/topic"):
        monkeypatch.delenv("NTFY_URL", raising=False)
        if value is not None:
            monkeypatch.setenv("NTFY_URL", value)
        assert notify.load() is None
    monkeypatch.setenv("NTFY_URL", "https://ntfy.sh/prints-abc/")
    monkeypatch.setenv("NTFY_TOKEN", "tk_1")
    cfg = notify.load()
    assert cfg == notify.Ntfy("https://ntfy.sh", "prints-abc", "tk_1")
    assert cfg.reply_topic == "prints-abc-verdict" and cfg.headers == {"Authorization": "Bearer tk_1"}


def test_message_names_the_print_and_offers_three_verdicts(monkeypatch, tmp_path):
    rid = _store(monkeypatch, tmp_path)
    body = notify.message(NTFY, oc.get(rid))
    assert body["topic"] == "prints-abc" and body["title"] == "Print finished: cube.gcode"
    assert body["message"] == "Took 1 h 12 min. How did it turn out?" and "priority" not in body
    assert [(a["label"], a["url"], a["body"]) for a in body["actions"]] == [
        (v.capitalize(), "https://ntfy.example/prints-abc-verdict", f"{rid} {v}") for v in notify.VERDICTS]
    assert all("headers" not in a for a in body["actions"])


def test_a_failed_print_is_marked_urgent_and_a_token_rides_on_the_buttons(monkeypatch, tmp_path):
    rid = _store(monkeypatch, tmp_path, status="klippy_shutdown")
    body = notify.message(notify.Ntfy("https://n", "t", "tk_1"), oc.get(rid))
    assert body["title"] == "Print failed: cube.gcode" and body["priority"] == 4
    assert body["actions"][0]["headers"] == {"Authorization": "Bearer tk_1"}


@respx.mock
async def test_announce_posts_the_note_and_survives_a_dead_server(monkeypatch, tmp_path):
    rid = _store(monkeypatch, tmp_path)
    route = respx.post("https://ntfy.example").mock(return_value=httpx.Response(200, json={}))
    assert await notify.announce(NTFY, rid) is True
    assert json.loads(route.calls.last.request.content)["title"] == "Print finished: cube.gcode"
    route.mock(side_effect=httpx.ConnectError("down"))
    assert await notify.announce(NTFY, rid) is False


def test_a_tapped_verdict_fills_an_empty_one_and_never_replaces_one(monkeypatch, tmp_path):
    rid = _store(monkeypatch, tmp_path)
    for junk in ("", "hello", f"{rid} wonderful", "999 good", f"{rid}"):
        assert notify.apply_reply(junk) is None
    assert notify.apply_reply(f"{rid} flawed") == rid and oc.get(rid)["human_verdict"] == "flawed"
    assert notify.apply_reply(f"{rid} good") is None and oc.get(rid)["human_verdict"] == "flawed"
    oc.set_verdict("warped at the corners", "cube.gcode")      # record_verdict's own words win
    assert notify.apply_reply(f"{rid} good") is None and oc.get(rid)["human_verdict"] == "warped at the corners"


def test_a_tap_without_a_store_changes_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("PRINT_OUTCOMES_DIR", str(tmp_path / "none"))
    assert notify.apply_reply("1 good") is None and oc.is_available() is False


@respx.mock
async def test_listen_stores_replies_from_the_stream(monkeypatch, tmp_path):
    rid = _store(monkeypatch, tmp_path)
    lines = [{"id": "a", "event": "open"}, {"id": "b", "event": "message", "message": f"{rid} failed"},
             {"id": "c", "event": "keepalive"}]
    route = respx.get("https://ntfy.example/prints-abc-verdict/json").mock(
        return_value=httpx.Response(200, text="\n".join(json.dumps(l) for l in lines) + "\nnot json\n"))

    class Stop(Exception):
        pass

    async def stop(_seconds):
        raise Stop

    monkeypatch.setattr(notify.asyncio, "sleep", stop)
    shared = []

    async def on_verdict(row_id):
        shared.append(row_id)

    try:
        await notify.listen(NTFY, on_verdict)
    except Stop:
        pass
    assert oc.get(rid)["human_verdict"] == "failed" and shared == [rid]
    assert route.calls.last.request.url.params["since"] == notify.REPLAY


async def _run_capture_once(monkeypatch, tmp_path, ntfy_url):
    """capture.run() with a fake Moonraker that sends one finished job and then closes."""
    monkeypatch.setenv("PRINT_OUTCOMES_DIR", str(tmp_path))
    monkeypatch.setenv("MOONRAKER_URL", "http://x:7125")
    monkeypatch.delenv("NTFY_URL", raising=False)
    if ntfy_url:
        monkeypatch.setenv("NTFY_URL", ntfy_url)
    stop, sent, listening, shared = capture.asyncio.Event(), [], [], []

    stored = []

    class Client:
        base_url = "http://x:7125"
        def __init__(self, cfg): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): pass
        async def server_info(self): return {}
        async def history_list(self, limit): return [{**JOB, "job_id": "OLD", "end_time": 100.0}]
        async def store_verdict(self, job_id, verdict): stored.append((job_id, verdict))

    class Socket:
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): pass
        async def send(self, _): pass
        async def __aiter__(self):
            yield json.dumps({"method": "notify_history_changed", "params": [{"action": "finished", "job": JOB}]})
            stop.set()

    async def announce(cfg, rid):
        sent.append((cfg.topic, oc.get(rid)["job_id"]))
        await capture.asyncio.sleep(0)  # let the listener task start, as real network waits do

    async def listen(cfg, on_verdict):
        listening.append(cfg.reply_topic)
        oc.set_verdict("flawed", "cube.gcode")
        await on_verdict(oc.recall(limit=1)[0]["id"])   # a tap arrives: capture copies it to the printer
        shared.append(True)
        await capture.asyncio.Event().wait()

    async def no_wait(delay):
        return delay

    monkeypatch.setattr(capture, "MoonrakerClient", Client)
    monkeypatch.setattr(capture.websockets, "connect", lambda *a, **k: Socket())
    monkeypatch.setattr(capture, "_after_disconnect", no_wait)
    monkeypatch.setattr(notify, "announce", announce)
    monkeypatch.setattr(notify, "listen", listen)
    await capture.run(stop)
    assert sorted(r["job_id"] for r in oc.recall(limit=5)) == ["00F0A2", "OLD"]  # both recorded either way
    assert stored == ([("00F0A2", "flawed")] if shared else [])
    return sent, listening


async def test_capture_announces_live_finishes_only_and_listens_for_replies(monkeypatch, tmp_path):
    sent, listening = await _run_capture_once(monkeypatch, tmp_path, "https://ntfy.example/prints-abc")
    assert sent == [("prints-abc", "00F0A2")]  # the job caught up from history is not announced
    assert listening == ["prints-abc-verdict"]


async def test_capture_sends_nothing_when_ntfy_is_not_set(monkeypatch, tmp_path):
    assert await _run_capture_once(monkeypatch, tmp_path, None) == ([], [])
