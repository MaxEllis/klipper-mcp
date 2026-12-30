# klipper-mcp

Watch and drive a Klipper 3D printer through Moonraker from Claude or any MCP client, and
remember how every print actually turned out.

It talks to Moonraker's HTTP and websocket APIs, so it works with any printer Moonraker
already manages. It does not talk to the printer directly. It can take a still from a camera
Moonraker knows, but it never streams video.

## Install

You need [uv](https://docs.astral.sh/uv/) and your printer's Moonraker address. Nothing else has
to be installed first: `uvx` fetches klipper-mcp from PyPI the first time it runs.

Claude Code:

```bash
claude mcp add klipper -e MOONRAKER_URL=http://printer.local:7125 -- uvx klipper-mcp
```

Claude Desktop and other clients that take a JSON config:

```json
{
  "mcpServers": {
    "klipper": {
      "command": "uvx",
      "args": ["klipper-mcp"],
      "env": { "MOONRAKER_URL": "http://printer.local:7125" }
    }
  }
}
```

The package has two commands: `klipper-mcp` (the MCP server) and `klipper-mcp-capture` (the
always-on outcome recorder, see below). `uv tool install klipper-mcp` puts both on your path.

To only watch the printer, add `KLIPPER_MCP_READ_ONLY=1` (see Safety).

To work on the code, clone the repo and run `uv sync --all-extras`, then `uv run pytest`.

## Configuration

Environment variables. Only `MOONRAKER_URL` is required; the rest are optional (defaults shown):

| Variable | Default | Purpose |
|---|---|---|
| `MOONRAKER_URL` | none, required | Your printer's Moonraker endpoint, for example `http://printer.local:7125`. Without it every tool returns an error that names this variable, and the capture service exits. |
| `MOONRAKER_FALLBACK_URL` | none | A second address for the same printer, for example its fixed IP `http://192.0.2.10:7125`. Tried if the primary is unreachable (mDNS names drop sometimes; a fixed IP does not). Whichever URL answers is remembered for the rest of the process, so later calls skip the dead one; if the remembered URL stops answering, both are tried again. |
| `MOONRAKER_TIMEOUT` | `15` | Seconds allowed for a whole request (read/write phases). |
| `MOONRAKER_CONNECT_TIMEOUT` | `3` | Seconds allowed to connect. Kept short so an mDNS name that no longer resolves fails over to the IP in seconds, not after the full request timeout. |
| `PRINT_OUTCOMES_DIR` | `~/.orcaslicer-mcp/outcomes` | Directory holding `outcomes.db`, the print-outcome store shared with orcaslicer-mcp. |
| `KLIPPER_MCP_READ_ONLY` | off | Set to `1` to leave out every tool that changes the printer. See Safety. |
| `PRINTER_ID` | the host name in `MOONRAKER_URL` | Tag written on every recorded row. Only matters once a second printer exists. orcaslicer-mcp uses the same rule for its printer address, so both tag a print alike when they point at the same host. |
| `NTFY_URL` | none | A topic address on an [ntfy](https://ntfy.sh) server, for example `https://ntfy.sh/prints-x7Kq2mB9`. When set, the capture service sends a note to that topic as each print ends and reads the verdict you tap. Unset, nothing is sent anywhere. See "Notes on your phone". |
| `NTFY_TOKEN` | none | An ntfy access token, for a topic that needs one. |

There is one printer behind this server. If you have more than one, run a separate instance
per printer with its own `MOONRAKER_URL` and `PRINTER_ID`.

Auth is whatever Moonraker itself trusts, LAN-only. There is no separate token or login layer
in klipper-mcp.

## Tools

### Read (no confirmation needed, nothing is changed)

- `get_printer_status` - live Klipper state, current job, temps, fan, pressure advance, Z
  offset, speed/flow factors, toolhead position, in one call.
- `get_printer_info` - Klipper state, the full state message (why it's shut down and how to
  recover), software version, hostname.
- `list_print_history` - recent jobs from Moonraker history: result, duration, filament grams,
  layer height, filament preset.
- `list_gcode_files` - files staged on the printer, newest first.
- `get_console` - the console, as Mainsail or Fluidd show it: the commands sent and what Klipper
  answered.
- `wait_until_idle` - waits until Klipper has finished what it is running, such as homing or a
  calibration macro. It returns at once while a print is running, or when Klipper isn't ready.
- `get_printer_sensors` - every heater, temperature sensor, fan and filament sensor, by name.
- `get_bed_mesh` - the loaded mesh, with its lowest point, highest point and spread.
- `get_power_devices` - the power devices Moonraker controls and their state. It never switches
  one.
- `get_camera_snapshot` - a still from a camera Moonraker knows.
- `query_objects` - raw Klipper object state for anything the other tools don't cover. With no
  names it lists the objects.
- `list_config_files`, `read_config_file` - the files in the printer's config folder.

On a printer with more than one extruder, `get_printer_status` lists each one (`extruder1`,
`extruder2`, ...), says which is active, and gives each one's pressure advance.

### Control (two-phase, gated)

Every control tool except `emergency_stop` takes a `confirm_id` argument. The first call
changes nothing and returns a preview: the exact action, the exact g-code it would send, the
printer's current relevant values, and a one-time `confirm_id`. The tool acts only when it is
called again with the same arguments and that id. The id works once, for ten minutes, and only
for the action that was previewed: a different temperature, another script, a g-code file or
config file that changed in between, or a different print job is refused and needs a new
preview. This gate is enforced by the server itself, not by the MCP client, because a client
can run with permission prompts turned off - see `src/klipper_mcp/gate.py`.

- `set_temperature` - set an extruder or bed heater target. A second extruder goes by its
  Klipper name, such as `extruder1`. Fixed ceilings: extruder 300C, bed
  110C. Klipper still refuses anything above the `max_temp` in your `printer.cfg`. Refused if
  Klipper is not in the `ready` state.
- `pause_print`, `resume_print`, `cancel_print` - job control. `cancel_print` is irreversible.
- `tune_live` - adjust pressure advance (0..1), Z offset (-2..2 mm), flow percent (50..150),
  fan percent (0..100) on the running or next print. Ranges are enforced; each provided value
  becomes its own g-code line sent under one confirmation.
- `send_gcode` - send raw g-code or a Klipper macro, verbatim, no rewriting. Every line is read
  first, the way Klipper reads it. A value outside the ranges above is refused: nozzle and bed
  temperatures (`M104`, `M109`, `M140`, `M190`, `SET_HEATER_TEMPERATURE`, `PID_CALIBRATE`),
  pressure advance, Z offset and flow. The preview's `checks` list names each line that heats,
  moves the head, restarts Klipper, saves config, turns the motors off or runs one of your own
  macros, with a `caution` or `danger` level. The checks read only the text you send. They can't
  see what a macro does inside, so a macro that heats past the ranges is not caught here
  (Klipper's `max_temp` still applies). This is the general escape hatch behind the specific
  tools above; prefer those when they fit.
- `firmware_restart` - run `FIRMWARE_RESTART` to recover Klipper from a shutdown state. Unlike
  the other control tools, this one works even when Klipper is not ready (it is the fix for
  not-ready).
- `start_print` - start a print. Takes either a local g-code file on this machine (uploaded to
  the printer under its basename) or a filename already staged on the printer. A bare name that
  also exists as a local file in this server's working directory is treated as local and
  uploaded; the preview's `upload_needed` and `overwrites_existing` fields show which. Refused
  unless Klipper is ready and idle.
- `write_config_file` - replace a file in the printer's config folder. The preview is a diff.
  The old file is copied to `<name>.<time>.bak` first. Klipper reads the new file at its next
  restart; this tool doesn't restart it.

A command can take longer than `MOONRAKER_TIMEOUT`. Homing does, and so does a long macro,
because Moonraker answers only once the command is done. When the answer doesn't come, the
tool says the command was sent with no reply and tells you to check the printer. It never
sends the command again, and it doesn't try the fallback address for it either, since that
could run the command twice. A read that times out still tries the fallback address.

`emergency_stop` is the one exception: it acts immediately, with no preview and no `confirm`
argument, because a confirmation round-trip would defeat the point of an emergency stop. It
halts the printer at once (heaters and motors off); recover with `firmware_restart`.

### Memory

- `record_verdict` - attach a short human quality note ("warped", "clean", "layer shift at
  40%") to a finished print in the shared outcome store. Defaults to the most recently finished
  print.

## The capture service

`klipper-mcp-capture` is meant to run always-on, from the systemd unit in `deploy/`. It holds a
Moonraker websocket connection and, for
every print that finishes (completed, cancelled, or otherwise ended), records a row in the
shared SQLite store: job id, result, duration, filament grams, and whatever slicer settings
Moonraker's own g-code metadata carries. On every reconnect it also backfills from Moonraker's
REST history for anything finished while the service was down, so a restart or network blip
does not lose a job.

The unit file uses placeholders (`youruser`) for everything that differs between machines and
carries no printer address. Install it, then put your own values in a drop-in, which survives
reinstalling the unit file:

```bash
sudo cp deploy/klipper-mcp-capture.service /etc/systemd/system/
sudo systemctl edit klipper-mcp-capture
```

In the editor that opens, add your user, paths and printer address. The values below are
examples:

```ini
[Service]
User=alice
Group=alice
WorkingDirectory=/home/alice/klipper-mcp
ExecStart=
ExecStart=/home/alice/klipper-mcp/.venv/bin/klipper-mcp-capture
Environment=
Environment=MOONRAKER_URL=http://printer.local:7125
Environment=MOONRAKER_FALLBACK_URL=http://192.0.2.10:7125
Environment=PRINT_OUTCOMES_DIR=/home/alice/.orcaslicer-mcp/outcomes
ReadWritePaths=
ReadWritePaths=/home/alice/.orcaslicer-mcp/outcomes
```

The empty `ExecStart=`, `Environment=` and `ReadWritePaths=` lines clear the placeholder values.
Without them systemd adds to those settings instead of replacing them. Create the store folder
before the first start, then run `sudo systemctl enable --now klipper-mcp-capture`.

Without `MOONRAKER_URL` the service logs `MOONRAKER_URL is not set` and exits, and systemd keeps
restarting it until the address is there.

The unit runs sandboxed: read-only view of the system and home directory except the outcome
store folder, private `/tmp`, no new privileges, no capabilities, and a `@system-service`
syscall filter. The service can only write to the folder in `ReadWritePaths=`, and that folder
must exist before it starts. If you move `PRINT_OUTCOMES_DIR`, move `ReadWritePaths=` with it.

### Notes on your phone

This is off until you set `NTFY_URL`. With it, the capture service sends a note through
[ntfy](https://ntfy.sh) when a print ends: "Print finished", "Print cancelled" or "Print failed",
the file name, and how long the job took. A failed print is sent at high priority. The note has
three buttons: Good, Flawed and Failed. Tapping one stores that word as the print's verdict, the
same field `record_verdict` writes. A tap only fills an empty verdict, so what you wrote with
`record_verdict` is never replaced.

A verdict, tapped or written with `record_verdict`, is also kept in Moonraker's own database
(namespace `klipper_mcp`, key `verdicts.<job id>`). The outcome store is a file on one machine;
the printer is what every machine can reach, so orcaslicer-mcp on another computer reads the
verdict from there when it lists the print history.

To set it up, install the ntfy app, pick a topic name nobody could guess, and subscribe to it in
the app. Then add `Environment=NTFY_URL=https://ntfy.sh/<your-topic>` to the drop-in and restart
the service. On ntfy.sh anyone who knows the topic name can read the notes and send a verdict, so
treat the name like a password. The taps go to a second topic, the same name with `-verdict` on
the end, which the service reads over an outgoing connection. No port is opened on this machine.

What leaves your network is the file name, the result and the duration of each print, and the
verdict you tap. To keep those at home, run your own ntfy server and put its address in
`NTFY_URL`; set `NTFY_TOKEN` if the topic is protected. Only prints that end while the service is
connected are announced. A print it catches up on after a restart is recorded without a note.

The store is `outcomes.db` in `PRINT_OUTCOMES_DIR`. Without that variable it is in
`~/.orcaslicer-mcp/outcomes`. orcaslicer-mcp owns the schema: `src/klipper_mcp/outcomes.py` is a
vendored copy of its store module (do not edit it here, re-copy it from orcaslicer-mcp). The store
is a plain SQLite file, safe to read from outside this project.

Inspect the last 10 recorded prints:

```bash
sqlite3 ~/.orcaslicer-mcp/outcomes/outcomes.db \
  'select gcode_filename,result,filament_g,human_verdict from prints order by id desc limit 10'
```

## Safety

- Every control tool but `emergency_stop` is two-phase: the first call previews and returns a
  one-time `confirm_id`, the second call with that id acts. The id is tied to the exact action
  shown, so what runs is what was previewed. This is enforced in the server, not left to the MCP
  client, because a client can run with permission prompts turned off.
- The id proves which action was previewed. It does not prove a person approved it: an assistant
  that ignores its instructions can ask for a preview and use the id itself. For a printer nobody
  is watching, use read-only mode or your client's own permission prompts.
- Read-only mode: start the server with `KLIPPER_MCP_READ_ONLY=1` and the tools that change the
  printer are never registered, so a client can't call or even list them. What is left is every
  read tool, `emergency_stop` (stopping is always allowed) and `record_verdict` (a note in the
  outcome store, nothing on the printer).
- `set_temperature` and `tune_live` enforce fixed numeric ranges; out-of-range values are
  refused before anything is sent. `send_gcode` applies the same ranges to raw g-code.
- Most control tools require Klipper to be in the `ready` state first; `firmware_restart` is the
  deliberate exception, since it exists to recover from not-ready.
- `emergency_stop` is immediate by design: no preview, no confirm, because a delay would defeat
  its purpose.
- This is a LAN-only tool talking to a LAN-only Moonraker instance. There is no remote access
  and no camera integration.

## Releasing

Tests run on Linux, macOS and Windows for every push and pull request (`.github/workflows/test.yml`).

Publishing a GitHub release tagged `vX.Y.Z` uploads that version to PyPI
(`.github/workflows/publish.yml`). The tag has to match `version` in `pyproject.toml`, and the
tests run again first. The upload uses PyPI trusted publishing, so no token is stored. The
publisher is registered once on PyPI, under the project's Publishing settings: owner `MaxEllis`,
repository `klipper-mcp`, workflow `publish.yml`, environment `pypi`.

## Companion project

[orcaslicer-mcp](https://github.com/MaxEllis/orcaslicer-mcp) slices models with OrcaSlicer. Since
orcaslicer-mcp 0.1.10 the two servers close the loop through a shared outcome store:
`save_gcode` saves the sliced G-code and records the slice (model, geometry, full settings) under a
filename; `start_print` here uploads that same file and starts it; the capture service writes the
real result onto the same row when the job finishes; and `recall_prints` reads it back before the
next slice of the same model. orcaslicer-mcp owns the SQLite schema; this project carries a
vendored copy of its store module.

## License

AGPL-3.0-only.
