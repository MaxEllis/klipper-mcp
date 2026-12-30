"""Async Moonraker REST client. Mirrors orcaslicer-mcp's OrcaClient shape."""
from __future__ import annotations
import asyncio
from pathlib import Path
from urllib.parse import quote
import httpx
from .config import Config
from .errors import NoReply, NotReachable, error_from_status


# Process-wide memory of which URL last answered, keyed by the configured primary URL.
# Every tool call builds a fresh client, so without this each call would re-pay the mDNS
# failure (connect timeout) before reaching the fallback IP. Cleared when the remembered
# URL stops answering, so a printer that moves back to its mDNS name is re-learned.
_LEARNED: dict[str, str] = {}

# Errors raised before any byte of the request left this machine. Only these are safe to retry
# on the other URL for a request that changes something: after a read timeout the printer may
# already be running the command (Moonraker holds a gcode/script reply until the macro ends).
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class MoonrakerClient:
    def __init__(self, cfg: Config):
        self._cfg = cfg
        self._base = _LEARNED.get(cfg.base_url, cfg.base_url)
        self._tried: set[str] = set()
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(cfg.timeout, connect=cfg.connect_timeout))

    async def __aenter__(self) -> "MoonrakerClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._http.aclose()

    @property
    def base_url(self) -> str:
        return self._base

    def _candidates(self) -> list[str]:
        return [u for u in (self._cfg.base_url, self._cfg.fallback_url) if u]

    def _next_base(self) -> str | None:
        """The next configured URL this client has not yet tried, or None when all are spent."""
        self._tried.add(self._base)
        for u in self._candidates():
            if u not in self._tried:
                return u
        return None

    async def _request(self, method: str, path: str, *, params=None, files=None, data=None):
        resp = await self._raw(method, path, params=params, files=files, data=data)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        return body.get("result") if isinstance(body, dict) else body

    async def _raw(self, method: str, path: str, *, params=None, files=None, data=None) -> httpx.Response:
        try:
            resp = await self._http.request(method, self._base + path, params=params, files=files, data=data)
        except httpx.TransportError as e:
            if method != "GET" and not isinstance(e, _NOT_SENT):
                # The request went out. Moonraker answered the connection, so it is not a dead URL,
                # and sending the request again could run the command twice.
                raise NoReply(f"Moonraker at {self._base} got the request but sent no reply "
                              f"({type(e).__name__}). The printer may still be running it.") from e
            # mDNS can fail while the wired IP still answers (or the reverse): try each configured
            # URL once per client, remember the one that answers, forget it if nothing does.
            nxt = self._next_base()
            if nxt is None:
                _LEARNED.pop(self._cfg.base_url, None)
                raise NotReachable(f"Moonraker not reachable at {self._base}: {e}") from e
            self._base = nxt
            return await self._raw(method, path, params=params, files=files, data=data)
        _LEARNED[self._cfg.base_url] = self._base
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            raise error_from_status(resp.status_code, body)
        return resp

    # --- read ---
    async def server_info(self) -> dict:
        return await self._request("GET", "/server/info")

    async def printer_info(self) -> dict:
        return await self._request("GET", "/printer/info")

    async def objects_query(self, objects: list[str]) -> dict:
        # Moonraker takes each object as a bare query key: ?extruder&heater_bed
        # objects must be single bare tokens (e.g. "extruder", "heater_bed") -- no
        # URL-encoding is applied here, so a name needing escaping would break the query.
        params = "&".join(objects)
        res = await self._request("GET", f"/printer/objects/query?{params}")
        return (res or {}).get("status", {})

    async def history_list(self, limit: int = 20, since: float | None = None) -> list[dict]:
        params = {"limit": limit, "order": "desc"}
        if since is not None:
            params["since"] = since
        res = await self._request("GET", "/server/history/list", params=params)
        return (res or {}).get("jobs", [])

    async def files_list(self, root: str = "gcodes") -> list[dict]:
        return await self._request("GET", "/server/files/list", params={"root": root}) or []

    async def objects_list(self) -> list[str]:
        return (await self._request("GET", "/printer/objects/list") or {}).get("objects", [])

    async def gcode_store(self, count: int) -> list[dict]:
        return (await self._request("GET", "/server/gcode_store", params={"count": count}) or {}).get("gcode_store", [])

    async def power_devices(self) -> list[dict]:
        return (await self._request("GET", "/machine/device_power/devices") or {}).get("devices", [])

    async def webcams(self) -> list[dict]:
        return (await self._request("GET", "/server/webcams/list") or {}).get("webcams", [])

    async def file_text(self, root: str, path: str) -> str:
        """A file's text from a Moonraker root. Moonraker sends the file itself, not a JSON envelope."""
        resp = await self._raw("GET", f"/server/files/{root}/{quote(path)}")
        return resp.text

    async def fetch_url(self, url: str) -> tuple[bytes, str]:
        """GET an absolute URL (a camera snapshot), returning (body, content type)."""
        try:
            resp = await self._http.get(url)
        except httpx.TransportError as e:
            raise NotReachable(f"{url} did not answer: {e}") from e
        if resp.status_code >= 400:
            raise error_from_status(resp.status_code, {})
        return resp.content, resp.headers.get("content-type", "")

    # --- write ---
    async def store_verdict(self, job_id: str, verdict: str) -> dict:
        """Keep a print's verdict in Moonraker's own database too, where orcaslicer-mcp's list_print_history
        reads it. The outcome store is one machine's file; the printer is what both machines can reach."""
        return await self._request("POST", "/server/database/item",
                                   params={"namespace": "klipper_mcp", "key": f"verdicts.{job_id}", "value": verdict})

    async def file_copy(self, source: str, dest: str) -> dict:
        return await self._request("POST", "/server/files/copy", data={"source": source, "dest": dest})

    async def upload_text(self, root: str, path: str, text: str) -> dict:
        folder, _, name = path.rpartition("/")
        return await self._request("POST", "/server/files/upload",
                                   files={"file": (name, text.encode(), "application/octet-stream")},
                                   data={"root": root, "path": folder})

    async def upload_gcode(self, local_path: str, filename: str) -> dict:
        # httpx streams a file object synchronously while encoding the multipart body, which
        # would block the event loop for a large gcode; read it on a worker thread instead.
        content = await asyncio.to_thread(Path(local_path).read_bytes)
        return await self._request("POST", "/server/files/upload",
                                   files={"file": (filename, content, "application/octet-stream")},
                                   data={"root": "gcodes"})

    async def print_start(self, filename: str) -> str:
        return await self._request("POST", "/printer/print/start", params={"filename": filename})

    async def print_pause(self) -> str:
        return await self._request("POST", "/printer/print/pause")

    async def print_resume(self) -> str:
        return await self._request("POST", "/printer/print/resume")

    async def print_cancel(self) -> str:
        return await self._request("POST", "/printer/print/cancel")

    async def gcode_script(self, script: str) -> str:
        return await self._request("POST", "/printer/gcode/script", params={"script": script})

    async def emergency_stop(self) -> str:
        return await self._request("POST", "/printer/emergency_stop")

    async def firmware_restart(self) -> str:
        return await self._request("POST", "/printer/firmware_restart")
