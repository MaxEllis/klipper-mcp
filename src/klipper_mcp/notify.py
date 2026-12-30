"""Push a note to the user's phone when a print ends, and ask how it turned out (ntfy).

Off unless NTFY_URL is set. The note carries up to three buttons; a tap posts "<row id> <verdict>" to a
second topic (the first one's name plus "-verdict"), which the capture service listens to, so the answer
comes back without any open port on this machine. A tapped verdict fills a row that has none and never
replaces one: record_verdict's free text always wins, and a replayed tap changes nothing.
"""
from __future__ import annotations
import asyncio, json, logging, os
from contextlib import closing
from dataclasses import dataclass
import httpx
from . import outcomes

log = logging.getLogger("klipper_mcp.notify")

VERDICTS = ("good", "flawed", "failed")
_TITLE = {"success": "Print finished", "cancelled": "Print cancelled"}  # anything else: "Print failed"
REPLAY = "12h"  # taps made while the service was down: ntfy.sh keeps messages this long


@dataclass(frozen=True)
class Ntfy:
    server: str
    topic: str
    token: str | None = None

    @property
    def reply_topic(self) -> str:
        return self.topic + "-verdict"

    @property
    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}


def load() -> Ntfy | None:
    """NTFY_URL is the whole topic address, for example https://ntfy.sh/prints-x7Kq2mB9. None when unset."""
    url = os.environ.get("NTFY_URL", "").strip().rstrip("/")
    server, _, topic = url.rpartition("/")
    if not topic or not server.startswith(("http://", "https://")):
        if url:
            log.warning("NTFY_URL is not a topic address like https://ntfy.sh/my-topic; no notes will be sent")
        return None
    return Ntfy(server, topic, os.environ.get("NTFY_TOKEN", "").strip() or None)


def _dur(seconds) -> str:
    h, m = divmod(max(1, int(round(float(seconds) / 60))), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def message(cfg: Ntfy, row: dict) -> dict:
    """The ntfy publish body for a finished print's store row."""
    result = row.get("result")
    took = f"Took {_dur(row['duration_s'])}. " if row.get("duration_s") else ""
    body = {"topic": cfg.topic, "title": f"{_TITLE.get(result, 'Print failed')}: {row.get('gcode_filename')}",
            "message": f"{took}How did it turn out?",
            "actions": [{"action": "http", "label": v.capitalize(), "method": "POST", "clear": True,
                         "url": f"{cfg.server}/{cfg.reply_topic}", "body": f"{row['id']} {v}",
                         **({"headers": cfg.headers} if cfg.token else {})} for v in VERDICTS]}
    if result not in _TITLE:
        body["priority"] = 4
    return body


async def announce(cfg: Ntfy, row_id: int) -> bool:
    """Send the note for a recorded print. A failure is logged and never raised: the print is already stored."""
    try:
        row = await asyncio.to_thread(outcomes.get, row_id)
        async with httpx.AsyncClient(timeout=10.0) as http:
            (await http.post(cfg.server, json=message(cfg, row), headers=cfg.headers)).raise_for_status()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("could not send the note for row %s: %s: %s", row_id, type(e).__name__, e)
        return False


def apply_reply(text: str) -> int | None:
    """Store a tapped verdict, "<row id> <verdict>", on a printed row that has none. Returns the row id it
    changed, else None (not a reply of ours, an unknown row, or a row that already has a verdict)."""
    rid, _, verdict = (text or "").strip().partition(" ")
    if not rid.isdigit() or verdict not in VERDICTS or not outcomes.is_available():
        return None
    with closing(outcomes.connect()) as conn:
        cur = conn.execute("UPDATE prints SET human_verdict=? WHERE id=? AND printed_at IS NOT NULL"
                           " AND human_verdict IS NULL", (verdict, int(rid)))
    return int(rid) if cur.rowcount else None


async def listen(cfg: Ntfy, on_verdict=None) -> None:
    """Read the reply topic for as long as the service runs, reconnecting after any error. `on_verdict`,
    when given, is awaited with the row id of each verdict stored."""
    since = REPLAY
    while True:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=120.0)) as http:  # keepalives come every 45 s
                async with http.stream("GET", f"{cfg.server}/{cfg.reply_topic}/json", params={"since": since},
                                       headers=cfg.headers) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(ev, dict) or ev.get("event") != "message":
                            continue
                        since = ev.get("id") or since
                        rid = await asyncio.to_thread(apply_reply, str(ev.get("message") or ""))
                        if rid is not None:
                            log.info("verdict from the phone stored on row %s", rid)
                            if on_verdict:
                                await on_verdict(rid)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a daemon must survive anything and retry
            log.debug("verdict listener: %s: %s; retrying in 30s", type(e).__name__, e)
        await asyncio.sleep(30)
