# SPE Amplifier Remote Control

A modern Python 3 remote control server for **SPE Expert** HF amplifiers (1.3K-FA, 1.5K-FA, 2K-FA) with a built-in web interface. Runs on a Raspberry Pi and serves a real-time dashboard to any browser on your network.

![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

## Features

- **Power On/Off** — remote power control via DTR line (on) and serial command 0x0A (off)
- **Full SPE protocol** — all commands from the official Application Programmer's Guide Rev 1.1, plus undocumented RCU commands
- **RCU (Remote Control Unit) mode** — live LCD display mirror streamed as binary frames; compatible with the MacExpert companion app
- **Orchestrated TUNE + band sweep (multi-radio)** — drives a transmit rig to key a clean carrier while the SPE's ATU sweeps: a **FlexRadio 6000** over SmartSDR **or** an **Expert Electronics SunSDR / ExpertSDR3** over TCI. Runs the SM5TOG-style ATU tune flow (carrier on → watch RCU TUNE-LED bit → check the result → carrier off) and sweeps the SPE manual's full sub-band table on demand. The active rig is chosen by `radio.kind` and can be picked/configured live from the client. Triggerable from MacExpert's SWEEP panel, the bundled web dashboard's SWEEP button, the Node-RED `/ui` SPE panel, and the Vue `/shack` SPE card — all read the same `tune_event` broadcasts.
- **Client-selected radio** — the operator picks Flex vs SunSDR and edits host/port/etc from the client (a `RADIO` settings panel in the bundled dashboard); the change applies live on the Pi and persists to `config.yaml`. No SSH, no restart.
- **Flex auto-discovery** — leave `flex.host` empty in `config.yaml` and spe-remote listens for the SmartSDR UDP broadcast on port 4992; the radio's IP and model are picked up automatically. Static config still wins when set.
- **Self-contained** — single process serves both WebSocket API and web UI (no Apache/Nginx needed)
- **Multi-client** — multiple browsers/devices can monitor the amplifier simultaneously
- **Mixed-client broadcast** — text JSON for browsers, binary frames for RCU-capable clients, same socket
- **Raw-TCP pass-through (optional)** — apps written for a directly attached amp (AetherSDR in ser2net raw mode, SPE's own software through a virtual COM port) connect to port 4002 and speak the amp's binary protocol. The server answers them from its own polls and forwards their commands, so the serial port keeps one owner and every WebSocket client keeps working — see [Raw TCP Pass-through](#raw-tcp-pass-through)
- **Real-time gauges** — SWR, drain current, PA temperature, voltage with canvas-based arc gauges
- **Reads the amp's own display** — the server takes the °C / °F unit off the home screen (`amp.temperature_unit: auto`), sees when a SET menu page is open, and keeps what the screen says. With a menu open the band sweep won't press TUNE, and an OPERATE from STANDBY that the amp ignores gets one DISPLAY key (which leaves the menu) and one more OPERATE, or a clear "OPERATE refused" message. Ideas from [danweecc/SPE-dash](https://github.com/danweecc/SPE-dash)
- **Alarm latch and trip log** — an alarm that is in the amp's STATUS for only a moment is kept (`alarm_event`) until a newer one replaces it. When the amp leaves OPERATE with no command from any client, the server reads the display for 3 s and logs one line with what it said (e.g. `CAT ERROR`)
- **Responsive** — works on desktop, tablet, and mobile
- **Auto-reconnect** — WebSocket and serial both reconnect automatically on failure
- **Threaded reader + async writer** — blocking reads survive USB-serial poll glitches that crash `serial_asyncio`
- **Graceful shutdown** — SIGINT/SIGTERM handler cancels tasks and closes the port cleanly
- **Configurable** — YAML config file for serial port, baud rate, polling intervals
- **Guided setup** — `./configure.sh` lists the Pi's `/dev/serial/by-id/` ports to pick from, asks which radio drives the tune (FlexRadio, SunSDR / TCI or none) and whether to open the raw-TCP port, checks what you type, and keeps your saved settings on re-run; `sudo ./install-service.sh --update` re-configures and restarts the live service with a diff preview
- **New-release notice** — shortly after start and then once a day (an hour later if GitHub couldn't be reached) the server asks GitHub whether a newer spe-remote release is out; if so, the dashboard shows a small banner with the release-notes link and the update command, and the log gets one line. One anonymous request, on its own thread, never on the amp control path, and it never updates anything itself (`updates.check: false` turns it off) — see [Updating](#7-updating)

## How It Works — One Server, Many Clients

The Python server is the **only** process that opens `/dev/ttyUSB0`. Every UI on every device connects to it over a single WebSocket on port 8888 — so the bundled browser dashboard, Node-RED running locally on the Pi, and MacExpert running on your laptop can all monitor and control the amp **simultaneously** with no serial-port contention.

```
                        SPE Amplifier
                              │
                          USB / RS-232
                              │
                              ▼
                     ┌──────────────────┐
                     │  /dev/ttyUSB0    │   ← only one process ever opens this
                     └────────┬─────────┘
                              │
                              ▼
                ┌─────────────────────────────┐
                │   spe-remote Python server  │
                │   on Raspberry Pi  :8888    │
                │   (systemd: spe-remote)     │
                └──────┬────────┬──────┬──────┘
                       │        │      │
            ws://pi:8888/ws (text JSON state + commands)
                       │        │      │
        ┌──────────────┘        │      └──────────────┐
        ▼                       ▼                     ▼
┌────────────────┐    ┌───────────────────┐    ┌────────────────┐
│ Web dashboard  │    │ Node-RED on Pi    │    │ MacExpert      │
│ http://pi:8888 │    │ ws://localhost... │    │ on your Mac    │
│ (any browser)  │    │ flow + automation │    │ (LCD mirror)   │
└────────────────┘    └───────────────────┘    └────────────────┘
```

**Why this matters:**
- Old way (Node-RED holding the serial port directly) — only one app at a time could talk to the amp.
- New way — every client sees the same live state, and any one of them can send commands.
- All commands go through the same parser/queue inside the server, so they can't collide on the wire.

**Drop-in flows for each client:**
- Browser: served from the Pi at `http://<pi>:8888/` — no install.
- Node-RED: import `docs/nodered-spe-ws-flow.json` (see [Node-RED Integration](#node-red-integration)).
- MacExpert: native macOS app — uses the same WebSocket, plus the binary RCU LCD mirror.
- Apps written for a direct serial link (AetherSDR, SPE's own software): the optional [raw-TCP pass-through](#raw-tcp-pass-through) on port 4002, which speaks the amp's own protocol.

## Web Interface

The web client displays:
- **Power ON / OFF** buttons with confirmation dialog and busy animation
- Power output bar (0–1500 W) with gradient
- SWR, drain current, temperature, and voltage gauges
- TX/RX status indicator (red pulse during TX, green during RX)
- Band, antenna, input, and power level information
- Warning and error alerts from the amplifier, then server notices (e.g. "OPERATE refused: the amp stayed in STANDBY"), then the last alarm or trip with its time and cause for 30 minutes. SWR from 31 up shows as **1:∞** with the needle at full scale (the amp sends ` inf `)
- Control buttons: Operate, ANT, TUNE, INPUT, POWER, BAND +/−. **Shift+O** presses Operate while the page is in front (not while typing in a field)
- A **Sound** switch next to the connection status, off until you switch it on (kept in that browser). Short tones for: SWR 2.0 or more in TX, a drop to STANDBY that this page didn't ask for, a new alarm or warning, and the end of a tune or sweep (another tone for a failure). The browser needs one click on the page before it plays sound, so the switch itself is that click; a page reloaded with Sound on arms itself on the first click or key. A phone may stop the sound while its screen is locked
- A unit link by the PA Temp gauge: **→ °C**, **→ °F** or **→ auto** (see below)
- A **new-release banner** under the status line when GitHub has a newer spe-remote release than the one running (see [Updating](#7-updating))

## Requirements

- Raspberry Pi (any model) or any Linux/macOS/Windows machine
- Python 3.9+
- SPE Expert amplifier connected via USB or RS-232
- `python3-venv` package (on Debian/Raspberry Pi OS)

## Quick Start

### 1. Clone the Repository

```bash
git clone https://github.com/vu2cpl/spe-remote.git
cd spe-remote
```

### 2. Run Setup

```bash
./setup.sh
```

This creates a Python virtual environment and installs all dependencies. On Raspberry Pi OS, it will also install `python3-venv` if needed.

### 3. Serial Port Access

```bash
sudo usermod -aG dialout $USER
# Log out and back in for this to take effect
```

### 4. Configure

The easiest path is the **interactive configurator**, which `setup.sh` runs
for you automatically the first time. You can also run it any time:

```bash
./configure.sh
```

On a Raspberry Pi it **lists the serial-port aliases under `/dev/serial/by-id/`
and lets you pick the right one** — no need to hunt for the path by hand. Then
it asks these optional questions:

1. **Which radio drives the orchestrated TUNE + band sweep:** a FlexRadio
   (SmartSDR: IP or auto-discovery, port, slice, tune power), a SunSDR /
   ExpertSDR3 (TCI: host, port, TRX, mode, tune drive), or **none**. It sets
   `radio.kind`, the key the server goes by, and keeps `flex.enabled` in step.
2. **The band plan for the sweep** (only asked when a tune radio is set):
   IARU Region 1, 2 or 3, India (VU), or none. A band plan is a set of
   tuning ranges that keeps the sweep to the part of each band you use, so
   tuning is quicker; it is not a licence check. It sets `sweep.region`. See
   [Band table](#band-table).
3. **Whether to open the [raw-TCP pass-through](#raw-tcp-pass-through) port**
   for apps such as AetherSDR (port, listen address, and whether a TCP client
   may switch the amp off). Answer **no** to leave it off.

Anything you've already configured is offered as the default, so **re-running
never loses your serial port, radio settings or TCP port** — press Enter to
keep them. Numbers are checked as you type (a port must be 1–65535, a slice
0–7, and so on), and you're asked again rather than ending up with a broken
file. Nothing is written until you've reviewed a diff and confirmed.

> The configurator only edits the host-specific keys (`serial.port` and the
> `radio:`, `flex:`, `tci:` and `tcp:` blocks) using comment-preserving in-place
> substitutions, so the rest of `config.yaml` — including all the explanatory
> comments — is left intact. A block an older `config.yaml` lacks is added,
> with its comments. `tcp.max_clients` is not asked; it stays at 4 unless you
> edit it by hand.

Prefer to edit by hand? `config.yaml` is plain YAML — here's the full shape:

```yaml
serial:
  port: /dev/serial/by-id/usb-FTDI_FT232R_USB_UART_XXXXXXXX-if00-port0
  baudrate: 115200
  timeout: 1.0

server:
  port: 8888
  host: "0.0.0.0"

polling:
  tx_interval: 0.2      # Poll rate during TX (seconds)
  idle_interval: 1.0     # Poll rate during RX/Standby
  heartbeat: 15          # Force state push interval
  stall_reopen: 2        # Reopen the port after N s with no bytes, or 2 s of
                         # unsent output (USB stall recovery; keeps DTR/RTS;
                         # backs off to 60 s); 0 = off

amp:
  temperature_unit: auto # auto = read off the amp's display; C or F fixes it

# Optional — only needed if you want orchestrated TUNE + band sweep.
# When `enabled: false` (the default), spe-remote runs exactly as before.
# See "Orchestrated TUNE and Band Sweep" below for details.
flex:
  enabled: false
  host: "192.168.1.148"   # Static LAN IP of your Flex 6000-series radio
  port: 4992              # SmartSDR TCP control port (default)
  slice_rx: 0             # Which slice to drive during tune cycles
  tune_power_watts: 10    # Carrier power for ATU sweeps (5–15 W typical)

# Optional — the daily new-release check is ON when this section is absent.
updates:
  check: true             # ask GitHub once a day for a newer release (dashboard banner); never auto-updates

# Optional — off when this section is absent. The amp's own protocol on a raw
# TCP port, for apps written for a direct serial link. NO authentication.
# See "Raw TCP Pass-through" below.
tcp:
  enabled: false
  host: "0.0.0.0"         # listen address; 127.0.0.1 or one LAN address to narrow it
  port: 4002              # the LP-100A server uses 4001
  max_clients: 4          # connections over this are closed at once
  allow_power_off: false  # forward a TCP client's SWITCH OFF (power ON is never reachable over TCP)

# Optional — every band sweeps in full when this section is absent. A band
# plan keeps the sweep to the part of each band you use (tuning ranges, not a
# licence check). ./configure.sh asks for the region. See "Band table" below.
sweep:
  region: vu              # r1 | r2 | r3 (IARU regions) | vu (India) | none
  limits_khz:             # optional per-band override, kHz [low, high]
    80m: [3500, 3700]
  band_check: true        # don't tune while the amp is on another band than the
                          # radio; false only if the amp has no CAT link

logging:
  level: INFO
```

> **Temperature unit:** the STATUS frame gives temperatures unit-less — it doesn't say whether 33 means 33 °C or 33 °F. The amp's home screen does (`29°C` at the end of its bottom row), so with `amp.temperature_unit: auto` (the default) the server reads the unit from there, starting from °C until it has seen the screen. `C` or `F` fixes the unit instead, for a screen layout the server can't read (it checks the 1.3K / 1.5K layout). The server stamps the unit onto every state update (`temperature_unit`, with `temperature_unit_auto` saying which way it was set) so the web client renders the correct symbol and scales the temperature gauge (0–80 in °C mode, 0–180 in °F mode). Idea from [danweecc/SPE-dash](https://github.com/danweecc/SPE-dash), which found the unit on the screen.
>
> You can also set it from the dashboard: the small link next to the PA Temp gauge label shows what a click switches to, **`→ °C`**, **`→ °F`** or **`→ auto`**. Clicking it sends `set_temp_unit:C` (or `:F`, `:auto`) over the WebSocket, the server updates in memory, **rewrites the line in its config file** so it survives restarts, and broadcasts the change to every connected client (browser + Node-RED + MacExpert) within a second. No SSH, no `systemctl restart`.

**Finding your serial port:**

```bash
# List USB serial devices
ls /dev/serial/by-id/

# Or check dmesg after plugging in
dmesg | grep ttyUSB
```

Using `/dev/serial/by-id/...` paths is recommended — they persist across reboots unlike `/dev/ttyUSB0`.

### 5. Install as a System Service (recommended)

```bash
sudo ./install-service.sh
```

That's it. The installer auto-detects your user and the install path, adds you to the `dialout` group if needed, and registers `spe-remote` with systemd so it starts on boot and restarts on failure.

Re-installing is safe: **`install-service.sh` never touches `config.yaml`**, so
your saved serial port, radio and raw-TCP settings are preserved across upgrades.

**Changing the serial port, the tune radio or the raw-TCP port later** — use the `--update` flag. It
re-runs the interactive configurator (which keeps your current values unless you
change them), **shows a diff of what will change**, and then restarts the running
service so the new config takes effect:

```bash
sudo ./install-service.sh --update
```

Useful commands afterwards:

```bash
sudo systemctl status spe-remote      # is it running?
sudo ./install-service.sh --update    # change serial port / radio / TCP port, then restart
sudo systemctl restart spe-remote     # restart after a hand-edit of config.yaml
sudo journalctl -u spe-remote -f      # tail logs live
sudo ./uninstall-service.sh           # remove the service later
```

#### 5.1. Or run in foreground (for testing)

If you'd rather see logs in your terminal:

```bash
./run.sh
```

Or detached, logs to `nohup.out`:

```bash
nohup ./run.sh &
```

> **Heads up:** only run *one* instance at a time. If the systemd service is already running, stop it first (`sudo systemctl stop spe-remote`) before launching `./run.sh`, otherwise both will fight for the serial port.

### 6. Open the Web Interface

Navigate to `http://<your-pi-ip>:8888/` in any browser.

This is the bundled dashboard. To also drive the amp from Node-RED on the same Pi or from MacExpert on your Mac, see the [How It Works](#how-it-works--one-server-many-clients) diagram above and the [Node-RED Integration](#node-red-integration) section.

### 7. Updating

spe-remote tells you when there is something to update to. About a minute after it starts, and then once a day, it asks GitHub for the latest [release](https://github.com/vu2cpl/spe-remote/releases); when that is newer than the running version, the dashboard shows a banner — *"spe-remote vX.Y.Z is available — release notes"* plus the update command — and the log (`journalctl -u spe-remote`) gets one line. It is a single anonymous request to `api.github.com` (no token, nothing about your station is sent), it runs on its own background thread so it can never hold up the amp, and failures (offline, rate-limited, a GitHub error) are silently ignored and retried an hour later — the once-a-day clock only restarts after a check that got an answer. It **never** downloads or installs anything. A development version (one with `dev` in its version number) does not check by itself.

To update, in the spe-remote folder on the Pi:

```bash
git pull --ff-only && sudo systemctl restart spe-remote
```

`git pull --ff-only` fetches the new code (and stops rather than merging if your clone has commits of its own), and the restart puts the running service on it. Your `config.yaml` settings carry over.

Only if a release changes the Python dependencies (`requirements.txt` — the release notes say so) run `./setup.sh` before the restart; it installs them and keeps your configuration. Likewise `sudo ./install-service.sh` is only needed when a release changes the systemd unit (it restarts the service itself).

> If `git pull` stops with *"Your local changes to … config.yaml would be overwritten"* (the dashboard writes the °C/°F and radio settings back into that file), use `git stash && git pull --ff-only && git stash pop` for the first step.

To turn the check off, set `updates.check: false` in `config.yaml` and restart. For testing, starting the server with `SPE_REMOTE_UPDATE_TEST_VERSION=0.0.1` makes it compare as if 0.0.1 were running, so the banner shows against the current release (this works on a development version too).

### 8. Optional: TLS and a login (reverse proxy)

spe-remote has no login of its own, so anything that can reach port 8888 on
the LAN can drive the amp. Binding it to `127.0.0.1` and putting
[Caddy](https://caddyserver.com/) on the LAN address adds TLS, an HTTP Basic
login and a cross-origin refusal. Node-RED on the Pi keeps using
`ws://127.0.0.1:8888/ws`, and MacExpert connects with **Use TLS (wss)**. The
steps, a tested Caddyfile and troubleshooting are in
[docs/REVERSE-PROXY.md](docs/REVERSE-PROXY.md).

The optional [raw-TCP pass-through](#raw-tcp-pass-through) is not behind that
login: it is a plain TCP port with no authentication. If you turn it on, keep
it to a trusted network or firewall it.

## Orchestrated TUNE and Band Sweep

spe-remote can drive a transmit rig to key a clean carrier while the SPE's ATU sweeps. Set `radio.kind` in `config.yaml` to pick the backend (`./configure.sh` asks for it) — `flex` (FlexRadio over SmartSDR), `tci` (Expert Electronics SunSDR / ExpertSDR3 over TCI), or `none` — and it exposes these additional WebSocket commands that any client (MacExpert, browser dashboard, Node-RED) can call:

| WS command | What it does |
|---|---|
| `radio_connect` | Open the rig connection. Sent when a client opens its Sweep menu, so the radio is ready by the time the operator hits Start. Idempotent. (`flex_connect` is a back-compat alias.) |
| `radio_disconnect` | Close the rig connection. Sent when a client closes its Sweep menu while idle. Ignored while a tune cycle is running. (`flex_disconnect` alias.) |
| `tune_single` | Run one ATU tune cycle on the rig's current freq. Sends SPE TUNE keycode, waits for the front-panel TUNE LED to come on (RCU byte 4 bit 6), keys the rig's tune carrier, waits up to 30 s for the amp to end the tune itself (LED off), checks the result, cuts the carrier. Tried up to 3 times; see [What counts as tuned](#what-counts-as-tuned). |
| `tune_band:<band>` | Sweep the SPE manual's recommended in-band sub-band centers. **The radio rules the band**: the rig's current freq is mapped to its ham band and that band is swept — the payload band (`160m`, `80m`, …, `6m`; also `auto` / `current` / empty) is overridden with a note if it disagrees, and only trusted when the rig's band can't be read. Auto-switches the amp to STBY, saves the operator's pre-sweep VFO freq + mode, tunes each sub-band in turn (up to 3 tries each, and a sub-band that still fails doesn't stop the sweep), then restores the VFO and hands OPERATE back iff it was on at the start. |
| `tune_stop` | Abort an in-progress single tune or sweep. The carrier-off command runs in a `finally` block — a stopped cycle always drops the carrier before exiting. |
| `get_config` / `set_radio_config:<json>` | Read / live-change the active radio + its settings from the client. See [Client-driven radio config](#client-driven-radio-config). |

The tune **sequence is radio-agnostic** — only the per-rig commands differ:

| Step | Flex (SmartSDR) | SunSDR (TCI) |
|---|---|---|
| Set freq | `slice t <s> <MHz>` | `vfo:<trx>,0,<Hz>;` |
| Set mode | `slice s <s> mode=CWU` | `modulation:<trx>,CW;` |
| Tune carrier | `transmit tune on/off` | `tune:<trx>,true/false;` |

**On-demand connection (the radio is only held while tuning).** spe-remote does **not** open the rig session at startup. It connects when the operator opens the Sweep menu (`radio_connect`) and drops it again as soon as the tune cycle or band sweep finishes — so the radio isn't marked "in use" the rest of the time, and it can be powered off until you actually need it (host resolution is deferred too). As a safety net the server also connects lazily at the start of any `tune_single` / `tune_band`, so a client that never sends `radio_connect` still works. Connection transitions broadcast as `tune_event` phases `RADIO_CONNECTING` → `RADIO_CONNECTED` → `RADIO_DISCONNECTED` (or `RADIO_ERROR`).

### Client-driven radio config

The active rig and its settings live in `config.yaml` (`radio.kind` + a `flex:` and a `tci:` section), but a client doesn't need to touch the file or restart the service. Sending `get_config` returns the current radio config as `{"config_event":"radio","radio":{kind, flex:{…}, tci:{…}}}`; sending `set_radio_config:<json>` (e.g. `{"kind":"tci","tci":{"host":"127.0.0.1","port":50001}}`) switches/edits the rig **live** — spe-remote validates the fields (a bad port / slice / TRX is refused whole with `RADIO_ERROR`, nothing applied), disconnects the old rig, rebuilds the backend, rewrites `config.yaml` (preserving comments), and broadcasts the new config. The snapshot carries `"persisted"`: `false` means the change is live but the file write failed, so it reverts on the next restart. The bundled dashboard's **RADIO** button is a working example. Changes are refused while a tune is running. Full contract: [`docs/CLIENT_RADIO_CONFIG.md`](docs/CLIENT_RADIO_CONFIG.md).

**SunSDR / TCI notes.** TCI is a WebSocket text protocol (default port 50001). `tci.trx` selects which receiver to key; tune power is left to ExpertSDR unless `tci.tune_drive` (percent) is set. Command set verified against the [sm5tog/sm5k-spe-tuner](https://github.com/sm5tog/sm5k-spe-tuner) reference. TCI works in Hz and the orchestrator in MHz — the conversion lives only in `spe/tci.py` (`set_frequency` out, `snapshot` back), so the band check's `band_for_freq()` sees MHz from either backend. spe-remote never writes to the radio on connect: ExpertSDR3's own startup dump populates the state cache, because TCI's two-argument `vfo:<trx>,<channel>;` request form is ambiguous enough that a firmware revision could read it as *set VFO to 0 Hz*.

Phase progress streams back to every connected client as JSON broadcasts on the same WS:

```json
{"tune_event": "BAND_CHECKED",  "tune_message": "radio rules: on 20m (14.0740 MHz) — sweeping 20m"}
{"tune_event": "VFO_SAVED",     "tune_message": "slice 0: 14.074000 MHz USB"}
{"tune_event": "STBY_SET",      "tune_message": "amp switched OPERATE → STBY (OPERATE will be restored when the tune is done)"}
{"tune_event": "SWEEP_STARTED", "tune_message": "20m: 7 sub-bands (14.025–14.325 MHz)", "ts": 1781867...}
{"tune_event": "SWEEP_STEP",    "tune_message": "1/7: 14.0250 MHz"}
{"tune_event": "STARTED",       "tune_message": "freq=14.025"}
{"tune_event": "LED_ON",        "tune_message": ""}
{"tune_event": "CARRIER_ON",    "tune_message": "Flex 10W"}
{"tune_event": "LED_OFF",       "tune_message": "amp ended the tune; checking result"}
{"tune_event": "TUNE_CHECKED",  "tune_message": "ATU SWR 1.00 (antenna 1.42), 8 W, within 1.5"}
{"tune_event": "CARRIER_OFF",   "tune_message": ""}
{"tune_event": "SUCCESS",       "tune_message": "cycle complete"}
... (next sub-band)
{"tune_event": "SWEEP_DONE",    "tune_message": "7/7 sub-bands tuned on 20m"}
{"tune_event": "VFO_RESTORED",  "tune_message": "slice 0: 14.074000 MHz USB"}
{"tune_event": "OPER_RESTORED", "tune_message": "amp restored STBY → OPERATE"}
```

#### What counts as tuned

The TUNE LED going off only says the amp has ended the tune, not that it found a match. So the carrier stays on a moment longer and spe-remote reads the amp's own status. A tune passes when:

- the **ATU SWR** (what the amp sees after the match, not the antenna SWR) is **1.5 or lower**,
- the amp reads power, and
- it reports no error and no warning (`POWER SWITCH HELD BY REMOTE` is ignored; it says nothing about the tune).

A tune that fails, or that the amp hasn't ended after 30 s, is tried again on the same frequency, **3 tries in all** (`TUNE_FAILED` with the reason, then `TUNE_RETRY`). Between tries spe-remote waits for the amp to leave TUNE mode by itself.

In a sweep, a sub-band that fails all 3 tries is noted (`SUBBAND_FAILED`) and the sweep goes on. If every sub-band passed it ends in `SWEEP_DONE`; otherwise it ends in one `FAIL`, sent last, after the VFO and OPERATE are restored, with a summary, e.g. `40m sweep finished: 7/8 sub-bands tuned; failed: 7.1880 MHz (ATU didn't finish within 30 s)`.

Some faults would fail every try, so they stop the tune or sweep at once: the amp left STBY, the radio link failed, the amp is still in TUNE mode 15 s after a failed try, or its display frames stopped for 3 s with the carrier on (the TUNE LED can't be seen then, so the carrier is cut), or the amp isn't on the radio's input or band. The limits are constants at the top of `spe/tune_orchestrator.py`.

**The amp must be on the radio's band.** Before pressing TUNE, spe-remote gives the amp up to 5 s to report the band the radio is on. If it doesn't, nothing is keyed and the run ends in `FAIL`, e.g. `amp is on 40m, radio on 10m (28.0740 MHz); nothing keyed`. If the amp changes band while the carrier is on, the carrier is cut at once. The usual cause is a stopped CAT link. This relies on the amp following the radio over CAT. An amp with no CAT link changes band only when it sees the carrier; for that, set `sweep.band_check: false`.

**The amp must be on the Flex's input.** With `radio.kind: flex`, spe-remote learns which input the Flex is on from the amp's own display: whichever input it last showed with `CAT FLEX`. There is nothing to configure, and it follows if you move the Flex. The amp changes input by itself when a radio on its other input presses PTT, so don't transmit on the other radio during a sweep: the sweep stops. If the amp is on another input, nothing is keyed and the run ends in `FAIL`, e.g. `amp is on input 2, the Flex is on input 1; nothing keyed`. If the amp changes input while the carrier is on, the carrier is cut at once. There is no input check until the display has shown `CAT FLEX` since spe-remote started, so an amp whose Flex input is set to another CAT type tunes as before.

Four UIs render the same broadcast stream as a sweep panel:

| UI | URL / app | Implementation |
|---|---|---|
| MacExpert app | macOS native | SwiftUI `SweepPanelView` modal — band picker, progress, Stop |
| Bundled web dashboard | `http://<pi>:8888/` | SWEEP button next to TUNE; inline panel in the controls row |
| Node-RED `/ui` | `http://<pi>:1880/ui` SPE tab | SWEEP button on the SPE Panel; collapsible panel below |
| Vue `/shack` | `http://<pi>/shack` SPE card | SWEEP in the 4-button controls grid; expandable panel inside the card |

All four send `tune_band:<band>` / `tune_stop` over the same WS and consume the same `tune_event` JSON, so the Pi-side orchestrator is the single source of truth. The bundled web dashboard also sends `flex_connect` / `flex_disconnect` as its Sweep panel opens and closes; the other clients can adopt those for a faster first tune, but don't have to — the server connects lazily at tune start regardless.

### Flex auto-discovery

When `flex.host` is empty (or omitted) in `config.yaml`, spe-remote listens on UDP port 4992 for the SmartSDR discovery broadcast that every Flex 6000-series radio emits ~1 Hz. The first packet that arrives during a 5 s window provides the radio's IP, model, callsign, and nickname; spe-remote logs them and connects:

```
Flex: flex.host empty — listening for SmartSDR discovery broadcast on UDP 4992 (up to 5s)…
Flex: discovered FLEX-6600 "6600" (VU2CPL) at 192.168.1.148
Flex: connected (version='1.4.0.0', handle='...')
```

If you want to pin a specific radio (multi-Flex shack) or skip the 5 s discovery wait, set `flex.host` explicitly — the static value always wins.

### Band table

The sub-band centers come from the SPE 1.5K-FA User Manual rev 3.2, Section 19 — 154 entries across 11 bands. spe-remote filters to in-amateur-band only by default (`HAM_BAND_EDGES` in `spe/spe_band_table.py`) so a sweep doesn't hit out-of-band freqs the rig refuses to TX. 60m has a special override because the manual's list predates the WRC-15 amateur 60m allocation; it sweeps the single freq at 5.357 MHz instead.

Those edges are deliberately loose (80m 3500–4000, 40m 7000–7300). A **band plan** keeps the sweep to the part of each band a station usually works, so a sweep is shorter. Pick it with `./configure.sh` (it writes `sweep.region`), or set it by hand:

| `sweep.region` | 160m | 80m | 40m | 6m |
|---|---|---|---|---|
| `r1` IARU Region 1 | 1810–2000 | 3500–3800 | 7000–7200 | 50000–54000 |
| `r2` IARU Region 2 | 1800–2000 | 3500–4000 | 7000–7300 | 50000–54000 |
| `r3` IARU Region 3 | 1800–2000 | 3500–3900 | 7000–7200 | 50000–54000 |
| `vu` India | 1800–2000 | 3500–3700 | 7000–7200 | 50000–54000 |
| `none` (or absent) | full edges | | | |

(kHz. 60m, 30m, 20m, 17m, 15m, 12m and 10m are the same in every plan.) These are **tuning ranges for convenience, not a statement of current allocations**, and spe-remote doesn't check a licence: you stay responsible for transmitting only where you may. For other ranges, add `sweep.limits_khz` (per band `[low, high]` kHz); it overrides the region for that band.

A sweep of a limited band only visits the manual's sub-band centres inside the range, and `SWEEP_STARTED` says how many it skipped (`80m: 10 sub-bands (3.510–3.690 MHz) (limited to 3500-3700 kHz, 15 outside skipped; …)`). With `vu`, 80m sweeps 10 centres (3.510–3.690 MHz) and 40m 8 (7.013–7.188 MHz); with `r1`, 80m sweeps 15 and 40m 8. The plan only trims the sweep: a single TUNE at the dial frequency and the band check (which band the radio is on) still use the full edges. The server logs the plan at start, e.g. `Band sweep band plan: India (VU): 160m 1800-2000, 80m 3500-3700, 40m 7000-7200, 6m 50000-54000 kHz`. A hand edit needs a restart (`sudo systemctl restart spe-remote`); `sudo ./install-service.sh --update` runs the configurator and restarts for you.

### Diagnostic / experimental tools

- `python3 -m spe.flex_cli --allow-tx` — interactive SmartSDR command-line driver. Defaults to read-only (`slice list`, `transmit info`); `--allow-tx` unlocks anything that could key the rig. Tail subscribed events with `--watch`.
- `python3 -m spe.flex_carrier_test` — single-shot 10 W carrier test: connects, sets freq, keys for 3 s, unkeys. For verifying basic Flex connectivity without invoking the orchestrator.

**Handing OPERATE back.** The amp ignores the OPERATE key while it is in TUNE, and after a tune that was cut short it can stay there for up to half a minute. spe-remote waits for the TUNE LED to go off (`OPER_WAIT`), then sends the key once.

### Constraints

- **One rig per Pi.** spe-remote talks to one Flex; multi-rig setups need separate config / Pi.
- **Operator picks the antenna; the radio picks the band.** Per the SPE manual's procedure the antenna is chosen with `[ANT]` before the sweep — spe-remote never touches antenna selection. The band, though, follows the radio: the slice freq is mapped to its ham band and *that* band is swept, overriding a stale menu pick with a note instead of refusing (the antenna on the amp follows the radio, so the radio's band is always the safe one to tune). The explicit pick is only trusted when the radio's band can't be read. STBY/OPERATE is handled for you — the amp is dropped to STBY for the sweep and OPERATE is restored afterwards iff it was on when the sweep started. The bundled web dashboard's band picker also auto-follows the amp's band (which tracks the radio via CAT).
- **Tunes in CW regardless of the operating mode.** The slice is switched to CW for the duration of the tune (and the original mode restored with the VFO afterwards): CW keys its carrier exactly on the dial freq, while DIGU/DIGL (and RTTY) carry a TX offset that, near a band edge, pushes the actual carrier out of band — where the Flex refuses to key and the cycle fails. Operator-observed on DIGU; automated from their own workaround ("switch to CW and tune").
- **No TUNE with a SET menu open.** On a menu page the amp's keys do other things (on MANUAL TUNE, TUNE while transmitting saves L/C to the sub-band), so the sweep stops with "a SET menu is open on the amp" instead of pressing TUNE. The menu test is the display's indicator bit (found by danweecc/SPE-dash on a 1.3K-FA) *and* the home table being absent, so a firmware where the bit means something else can't stop a sweep on the home screen.
- **Ethernet interlock not used.** SmartSDR's `interlock create type=AMP` is rejected by older firmware (1.4.0.0 in our test rig); direct `transmit tune on` works fine without it. Re-evaluate when newer firmware is in play.

## Raw TCP Pass-through

Some apps can only talk to an SPE Expert over its serial port: AetherSDR's SPE support, SPE's own Windows software, and anything else written for a directly attached amp. They can't share the port with spe-remote, and they don't speak its WebSocket. With the pass-through on, such an app connects to `tcp://<pi>:4002` and speaks the amp's own binary protocol there, as it would on the serial line. It behaves as if the amp were attached, while spe-remote stays the only process that opens the serial port. The dashboard, Node-RED and MacExpert keep working alongside it.

No client byte ever reaches the amp. spe-remote reads each command packet a client sends and acts on what it means:

| Client sends | spe-remote does |
|---|---|
| `55 55 55 01 90 90` (REQUEST status) | **Answers from cache**: sends the last CSV status frame the amp sent in reply to spe-remote's own polls, verbatim (`AA AA AA 43` … checksum `2C 0D 0A`, 76 bytes from a 1.5K-FA). While the amp is not replying it sends **nothing**, as an amp that is off would. Never forwarded. |
| `55 55 55 01 80 80` / `55 55 55 01 81 81` (RCU on / off) | Starts / stops sending this client the RCU LCD frames (`AA AA AA 6A` + payload, verbatim) that spe-remote already pulls from the amp every 0.5 s. Never forwarded. |
| Any other command packet the amp knows (`protocol.COMMANDS`: OPERATE, TUNE, BAND ±, ANT, INPUT, POWER, L/C ±, DISPLAY, SET, arrows, backlight, SWITCH OFF …) | **Forwarded**: queued with `send_command`, the same path a WebSocket command takes, so it can't collide with the polls on the wire. SWITCH OFF is **refused** unless `tcp.allow_power_off: true`, and then goes through the same power controller as the WebSocket's `power_off`. OPERATE and TUNE are **refused** while an orchestrated tune or sweep is running. Logged at INFO as `Raw TCP command from <ip:port>: <name>`; each refusal is one WARNING line naming the client. |
| Anything else (bad checksum, CNT other than 1, unknown codes, telnet / RFC 2217 negotiation, noise) | Dropped. The next `55 55 55` starts a fresh packet. |

What a client sees:

- **Fresh data at spe-remote's cadence.** The amp is polled once a second in RX / STANDBY and five times a second in TX (`polling.idle_interval` / `tx_interval`). A client that polls faster gets the same frame repeated until the next one comes in; its polls add nothing on the wire. Several requests that arrive together (after a network hiccup) get one reply.
- **Silence when the amp is off.** "Replying" means a CSV or RCU frame within `polling.amp_alive_threshold`, the same rule as the WebSocket's `serial: "up"`. The last frame is still served in STANDBY, where the amp slows its CSV replies but RCU frames keep proving it is on.
- **No Power ON.** Power ON needs the DTR line, which a TCP connection doesn't carry. Use the dashboard or any WebSocket client (`power_on`). An app's own DTR power-on does nothing here.
- **No Power OFF by default.** Because a TCP app can't switch the amp back on, its SWITCH OFF is refused unless `tcp.allow_power_off: true`.
- **No fighting a sweep.** While the dashboard runs a tune or band sweep, OPERATE and TUNE from TCP are refused. Status requests are still answered.
- **Vanished clients are dropped.** Accepted connections use TCP keepalive (first probe after 60 s idle, then every 10 s, 3 tries), so a peer that sleeps or drops off Wi-Fi without closing frees its `max_clients` slot after about 90 s.

Turn it on with `sudo ./install-service.sh --update` (or `./configure.sh`, then `sudo systemctl restart spe-remote`): answer **yes** to the raw-TCP question. Or add a `tcp:` section to `config.yaml` by hand (absent means off) and restart:

| Key | Default | Meaning |
|---|---|---|
| `tcp.enabled` | `false` | Listen at all |
| `tcp.host` | `0.0.0.0` | Listen address: all interfaces, or `127.0.0.1` / one LAN address |
| `tcp.port` | `4002` | TCP port (the LP-100A server uses 4001) |
| `tcp.max_clients` | `4` | Connections over this are closed straight away and logged as `Raw TCP: refusing …` |
| `tcp.allow_power_off` | `false` | Forward a client's SWITCH OFF (`0x0A`). Off: it is refused and logged |

The log shows `Raw TCP pass-through listening on …` at start and one line per client connect / disconnect. To check it from another machine, ask for one status frame. REQUEST is the only safe probe: every other code acts on the amp (`0x0D` toggles OPERATE, `0x09` starts the ATU, `0x0A` switches it off).

```bash
printf '\x55\x55\x55\x01\x90\x90' | nc -w 1 <pi> 4002 | xxd
# 76 bytes: aaaa aa43 … 2c0d 0a   (nothing at all while the amp is off)
```

**Client setups.** Point the app at `<pi>:4002` in **raw** mode, never telnet or RFC 2217. In those modes it sends negotiation bytes that are dropped, and it may wait for replies that never come.

- **AetherSDR:** in its SPE settings choose the ser2net (network) connection, host `<pi>`, port `4002`, raw.
- **Windows apps:** a virtual COM port driver that maps a COM port to a TCP client (for example com0com + hub4com, or HW Virtual Serial Port), in raw mode.
- **macOS apps:** a Virtual Serial Port Controller pair bridged by SDC COM-Spider in **TCP-C** mode. The setup is described, and was tested end to end with the LP-100A, in the [LP-100A-Server README](https://github.com/VU3ESV/LP-100A-Server/blob/feat/raw-tcp-emulation/README.md#macos-virtual-port-pair--sdc-com-spider). Three gotchas carry over. Port B's type is chosen in the port list (TCP-C; *N/A* leaves it unconnected). «as Server» routes replies; it does not make a TCP server. Leave *Send DTR/RTS to* unticked, and power the amp on from the dashboard. Tested end to end with SDR Workbench 1.3.5 and its built-in SPE Expert support on a 1.5K-FA: status, the LCD screen and OPERATE all work. COM-Spider does not reconnect after spe-remote restarts, so reconnect it by hand.

**Security.** There is no authentication. Anyone who can reach the port can send every amp command, OPERATE and TUNE included, and SWITCH OFF too with `tcp.allow_power_off: true`. Otherwise that is the same reach as the WebSocket, but it is **not** behind the Caddy login from [docs/REVERSE-PROXY.md](docs/REVERSE-PROXY.md). Leave it off unless you need it, and keep it to a trusted LAN (bind `tcp.host` to one interface, or firewall the port).

The design follows VU3ESV's raw-TCP emulation for the LP-100A wattmeter server ([VU3ESV/LP-100A-Server#4](https://github.com/VU3ESV/LP-100A-Server/pull/4)): answer from cache, forward intent, never bytes.

## SPE Serial Protocol

Based on the **SPE Application Programmer's Guide Rev 1.1** for Expert 1.3K-FA / 1.5K-FA / 2K-FA.

### Packet Format

```
0x55 0x55 0x55 [CNT] [DATA...] [CHK]
```

For single-byte commands: `CNT=0x01`, `CHK=DATA` (same byte).

### Command Set

All commands below are sent to the amp via WebSocket text messages — clients just send the bare name (e.g. `oper`). The Python server wraps them in the SPE packet format and writes them to the serial port.

| Hex  | Command        | WebSocket msg  | Description |
|------|----------------|----------------|-------------|
| 0x01 | INPUT          | `input`        | Toggle input port |
| 0x02 | BAND −         | `band_dn`      | Band down |
| 0x03 | BAND +         | `band_up`      | Band up |
| 0x04 | ANTENNA        | `antenna`      | Cycle TX antenna |
| 0x05 | L−             | `l_minus`      | ATU inductance minus |
| 0x06 | L+             | `l_plus`       | ATU inductance plus |
| 0x07 | C−             | `c_minus`      | ATU capacitance minus |
| 0x08 | C+             | `c_plus`       | ATU capacitance plus |
| 0x09 | TUNE           | `tune`         | Start ATU tuning |
| 0x0A | SWITCH OFF     | `power_off`    | Power OFF amplifier |
| 0x0B | POWER          | `power_level`  | Toggle power level (L/M/H) |
| 0x0C | DISPLAY        | `display`      | Display toggle |
| 0x0D | OPERATE        | `oper`         | Toggle Operate/Standby |
| 0x0E | CAT            | `cat`          | CAT mode |
| 0x0F | LEFT ARROW     | `left`         | Menu navigation left |
| 0x10 | RIGHT ARROW    | `right`        | Menu navigation right |
| 0x11 | SET            | `set`          | Menu enter/set |
| 0x80 | RCU ON         | `rcu_on`       | Enable live LCD mirror stream (undocumented) |
| 0x81 | RCU OFF        | `rcu_off`      | Disable live LCD mirror stream (undocumented) |
| 0x82 | BACKLIGHT ON   | `backlight_on` | Turn backlight on |
| 0x83 | BACKLIGHT OFF  | `backlight_off`| Turn backlight off |
| 0x90 | STATUS         | (auto)         | Request status string |

> **Note:** `rcu_on` / `rcu_off` are not in the official Programmer's Guide. They were reverse-engineered from the KTerm application traffic and are used internally by the server to drive the RCU LCD mirror — see the RCU section below.

### Response Frames

The amp multiplexes two response types on the same byte stream. Both are framed by three `0xAA` sync bytes, then a marker byte:

| Marker | Type       | Length | Description |
|--------|------------|--------|-------------|
| 0x43   | CSV status | 67 bytes + 2-byte checksum + `, CR LF` (76 bytes in all from a 1.5K-FA) | ASCII comma-separated status string (see below). The checksum is the sum of the 67 bytes, low byte first |
| 0x6A   | RCU frame  | Variable  | Proprietary binary LCD display payload; ends at next sync or quiet period |

The serial handler parses both inline, dispatching CSV frames to `on_state_update` and RCU frames to `on_rcu_frame`.

### Power On/Off

| Action     | Method | Notes |
|------------|--------|-------|
| **Power ON** | DTR hardware line toggle | No serial command exists; uses DTR/RTS sequence via USB-serial adapter |
| **Power OFF** | Serial command `0x0A` | SWITCH OFF — equivalent to pressing the front-panel OFF button |

> **Note:** When DTR is held high, it takes power mastering control — the amplifier shows "POWER SWITCH HELD BY REMOTE" warning and the front-panel power switch is overridden. Startup takes 3–4.5 seconds.

> **Stall reopens keep the lines where they are.** When the serial watchdog reopens a silent port, or one whose output is stuck (see Troubleshooting), it clears termios `HUPCL` before closing, so DTR does not drop, and opens the new handle with the same DTR/RTS levels. An amp held on by DTR stays on. If `HUPCL` can't be cleared, the reopen is skipped and the watchdog turns itself off for that run. The watchdog also holds off for `stall_reopen` seconds, and at least 6 s, after a power ON/OFF click, so it never cuts into the DTR sequence or the amp's boot; bytes arriving meanwhile do not shorten that hold. Commands sent while the port is being reopened are dropped and logged (`Command dropped, serial port is down`), not saved up and sent in a burst when it returns.

### Status String

The amplifier returns a 67-character ASCII comma-separated status string with 19 fields:

| Field | Contents |
|-------|----------|
| ID | `13K` (1.3K-FA), `15K` (1.5K-FA), `15T` (1.5K-FA Taurus) or `20K` (2K-FA) |
| Standby/Operate | `S` or `O` |
| RX/TX | `R` or `T` |
| Memory Bank | `A`, `B`, or `x` |
| Input | `1` or `2` |
| Band | `00` (160m) to `11` (4m) |
| TX Antenna + ATU | `0`–`6`, with `t`/`b`/`a` suffix |
| RX Antenna | Antenna number or `0r` |
| Power Level | `L`, `M`, or `H` |
| Output Power | Watts (4 chars) |
| SWR ATU | VSWR before ATU (` inf ` from 31 up) |
| SWR ANT | VSWR at antenna (` inf ` from 31 up) |
| V PA | Supply voltage |
| I PA | Drain current |
| Temp (upper) | Heatsink temp °C |
| Temp (lower) | Lower heatsink (2K-FA only) |
| Temp (combiner) | Combiner temp (2K-FA only) |
| Warnings | Single char code (see below) |
| Alarms | Single char code (see below) |

**Warning codes:** `M`=Alarm, `A`=No antenna, `S`=SWR, `B`=No band, `P`=Power limit, `O`=Overheat, `Y`=ATU N/A, `W`=Tune no power, `K`=ATU bypass, `R`=Remote hold, `T`=Combiner heat, `C`=Combiner fault, `2`=SO2R antenna selection error (1.3K-FA firmware 09_11_21_B_V3), `N`=None

**Alarm codes:** `S`=SWR limit, `A`=Amp protection, `D`=Overdrive, `H`=Excess heat, `C`=Combiner fault, `N`=None

A letter not in these lists is passed on as `WARNING x` / `ALARM x` rather than dropped. (The `15T` ID, warning `2`, ` inf ` and unknown letters came from [danweecc/SPE-dash](https://github.com/danweecc/SPE-dash)'s protocol notes.)

## RCU (Remote Control Unit) Mode

RCU is a streaming mode that mirrors the amplifier's front-panel LCD display over the serial link. When enabled, the amp emits binary frames (marker `0x6A`) every time the display changes, in addition to the regular CSV status polling.

### How the Server Uses RCU

1. On serial connect, the handler sends `CMD_REQUEST` (status) followed by `CMD_RCU_ON`.
2. A background task cycles `RCU_OFF` → `RCU_ON` every 500 ms to keep the stream alive — the amp sometimes stops emitting after a long quiet period.
3. A quiet-flush task force-terminates any half-received RCU frame after 300 ms of silence so static screens (no display changes) still emit their final frame.
4. Incoming RCU frame payloads are passed to the registered `on_rcu_frame` callback, which broadcasts them as **binary** WebSocket messages.
5. The server itself reads a few things off each frame (`spe/protocol.py`): payload byte 4's active-low indicators (bit `0x40` clear = TUNE LED on, bit `0x20` clear = a SET menu page is open), the input and CAT type on the home screen, the °C / °F glyph at the end of its bottom row, and the screen text for the trip log. On a 1.5K-FA the home screens read `F8` (STANDBY) and `E8` (OPERATE) and a SET menu page `D8`, as SPE-dash found on a 1.3K-FA. The log says `Amp display: SET menu open (indicator byte D8)` / `closed` when one opens and closes.

### Why Two Frame Types?

- **CSV status** — the machine-readable data (power, SWR, temps, warnings). Parsed into JSON and sent as WebSocket text messages. This is what the bundled browser dashboard consumes.
- **RCU frames** — the pixel-level view of the LCD. Lets a native client render an exact replica of the amplifier's front panel (including menu screens, settings, and power-on animations that aren't in the CSV).

### Clients

| Client       | Platform | Uses CSV | Uses RCU | Notes |
|--------------|----------|----------|----------|-------|
| Web dashboard | Browser | Yes      | No (drops binary) | Bundled in `web/` — opens at `http://<pi>:8888/` |
| MacExpert     | macOS   | Yes      | Yes      | Native Swift app; shares the same WebSocket contract |

The server broadcasts both frame types to all connected clients. Clients that don't know about RCU simply ignore binary messages.

### Sharing the Command Contract with MacExpert

The `COMMANDS` dict keys in `spe/protocol.py` are the canonical WebSocket command names. MacExpert's `SPEProtocol.swift` maintains a matching `wsCommandName` enum so both clients drive the amplifier identically. When adding a new command, update both sides.

## Architecture

### Threading Model (`serial_handler.py`)

The serial handler uses a hybrid thread + asyncio model instead of `pyserial-asyncio`:

```
┌────────────────────────────────────────────────────────────┐
│  Asyncio event loop (main thread)                          │
│   ├─ _poll_loop     ← periodic status requests             │
│   ├─ _command_loop  ← drains command queue, writes to port │
│   ├─ _rcu_tick_loop ← keeps RCU stream alive               │
│   ├─ _quiet_flush   ← flushes stalled RCU frames           │
│   ├─ _connection_watchdog                                   │
│   └─ Frame parser   ← drains receive buffer                │
│                                                             │
│      ▲                          │                           │
│      │ call_soon_threadsafe     │ _safe_write (with lock)   │
│      │                          ▼                           │
│  ┌──────────────────────────────────────────┐              │
│  │  Daemon thread: blocking serial.read()   │              │
│  │  → pushes raw chunks into asyncio queue  │              │
│  └──────────────────────────────────────────┘              │
└────────────────────────────────────────────────────────────┘
```

**Why not `serial_asyncio`?** Its internal `_read_ready` callback raises `SerialException("readiness to read but returned no data")` on Linux USB-serial adapters under moderate traffic. That bounces the port and breaks the RCU stream. The blocking `serial.Serial.read()` path used here never hits that bug, so the port stays up even under full RCU load.

**Writes** go through `_safe_write()`, which is guarded by a `threading.Lock` so the async command loop never interleaves packets with the RCU ticker. A write only queues the bytes in the kernel; it never waits for them to leave (no `flush()`, which is `tcdrain` with no timeout). When RF stops the FTDI's write side, the queued bytes never leave, and a `flush()` there once froze the whole server. Instead the stall watchdog checks every second that queued bytes are moving. If they make no progress for 2 s (doubling while it lasts, up to 60 s), it reopens the port the same DTR-keeping way as for a silent port. The close of such a port runs in its own thread, because the kernel waits up to 30 s for the unsent bytes, and the next open runs off the event loop because it waits for that close.

### Key Constants

| Constant | Value | Purpose |
|----------|-------|---------|
| `_RCU_TICK_INTERVAL` | 0.5 s | RCU OFF → ON cycle cadence |
| `_RCU_OFF_ON_GAP` | 0.05 s | Gap between RCU OFF and ON |
| `_RCU_QUIET_FLUSH` | 0.3 s | Force-flush stuck RCU frames after this much silence |
| `_READ_TIMEOUT` | 0.1 s | Blocking serial read timeout |
| `_MAX_BUFFER` | 4096 bytes | Receive buffer cap before discarding stale bytes |

### Lifecycle

1. `server.py` creates `SerialHandler`, `PowerController`, and the Tornado app.
2. Installs SIGINT/SIGTERM handlers that schedule `serial_handler.stop()` on the asyncio loop, then stop both Tornado and asyncio loops.
3. `serial_handler.start()` loops: open port → spawn reader thread → run the six asyncio tasks (poll, command, RCU tick, quiet flush, connection watchdog, stall watchdog) via `asyncio.wait(FIRST_COMPLETED)` → tear down on any task exit → reconnect after 3 s (at once after a stall reopen). Each reader thread has its own stop event, so a thread still finishing its last read can't tear down the port that replaced it.
4. On `stop()`: sets `_stop_reader` event, sends `RCU_OFF` to the amp and gives it up to 0.5 s to leave, closes the port, drops queued commands. The reader thread exits naturally once its port handle is closed.

## Service Internals

The Quick Start covers the basic install (`sudo ./install-service.sh`). This section is for what's inside the unit if you want to tweak it.

The unit is rendered from `systemd/spe-remote.service.template` and dropped at `/etc/systemd/system/spe-remote.service`. Highlights:

| Setting | Why |
|---|---|
| `Type=simple` | The Python server doesn't fork; it stays in the foreground. |
| `KillSignal=SIGTERM` + `TimeoutStopSec=10` | Lets the server's shutdown handler run — closes WebSocket clients with a proper close frame, stops keepalive, releases the serial port. Forced kill only after 10 s. |
| `Restart=always` / `RestartSec=5` | Auto-recovers from crashes or transient serial errors. |
| `After=network-online.target` | Starts after the Pi has its IP, so `host: 0.0.0.0` actually has interfaces to bind. |
| `User=<you>` / `Group=<you>` | Drops privileges. Must be in the `dialout` group for serial access — installer handles this. |
| `NoNewPrivileges=true`, `ProtectSystem=full`, `ProtectHome=read-only` | Modest hardening; none of these block serial or WebSocket I/O. |
| `StandardOutput/Error=journal` | Logs go to journald. View with `journalctl -u spe-remote -f`. |

After editing the template, re-run `sudo ./install-service.sh` to re-render and reload.

## Project Structure

```
spe-remote/
├── config.yaml                    # Configuration file
├── requirements.txt               # Python dependencies
├── setup.sh                       # One-time setup (creates venv, installs deps)
├── configure.sh                   # Interactive config: serial port, tune radio, raw-TCP port
├── configtool.py                  # Comment-preserving config.yaml editor used by configure.sh
├── run.sh                         # Foreground start
├── install-service.sh             # systemd installer (auto-detects user/path)
├── uninstall-service.sh           # systemd uninstaller
├── server.py                      # Main entry point (signal-safe shutdown)
├── power_spe_on.py                # Original OH2GEK power-on script (reference)
├── spe/
│   ├── __init__.py                # __version__ (bumped at every release)
│   ├── config.py                  # YAML config loader
│   ├── update_check.py            # Daily GitHub new-release check (banner + log line)
│   ├── protocol.py                # SPE commands, response markers, state parser
│   ├── power_control.py           # Power on (DTR) / off (0x0A) controller
│   ├── serial_handler.py          # Thread reader + asyncio writer, CSV+RCU framing
│   ├── websocket_handler.py       # Multi-client text+binary broadcast + keepalive
│   ├── tcp_passthrough.py         # Optional raw-TCP port speaking the amp's own protocol
│   ├── trip_watch.py              # Alarm latch + trip log (reads the screen after a drop)
│   ├── operate_guard.py           # OPERATE failsafe for a SET menu left open
│   └── app.py                     # Tornado app, no-cache static handler, /api/update
├── tests/                         # No-hardware tests: python3 tests/<file>.py
├── web/                           # Bundled browser dashboard (text JSON only)
│   ├── index.html
│   ├── style.css
│   └── app.js
├── systemd/
│   └── spe-remote.service.template
└── docs/
    ├── SPE_Remote_Control_User_Guide.pdf
    ├── generate_guide.py          # PDF generator script
    └── nodered-spe-ws-flow.json   # Sample Node-RED flow (WebSocket-based)
```

## Node-RED Integration

A ready-to-import Node-RED flow lives in `docs/nodered-spe-ws-flow.json`. It connects to this server's WebSocket on `ws://localhost:8888/ws` (so Node-RED, the browser dashboard, and MacExpert can all run at the same time without serial-port contention).

To import: Node-RED ☰ menu → Import → paste the file contents → Import. The flow adds a new dashboard group called "Amplifier (WS)" with the same buttons and gauges as the bundled web client.

## WebSocket API

Connect to `ws://<host>:8888/ws`

A browser may only connect from a page served by this server: an upgrade whose `Origin` host differs from the request's `Host` gets **403**. Without that check, any web page open in a browser on the LAN could power the amp on or key a tune. Native clients and Node-RED send no `Origin` and connect as before. A dashboard on another port (e.g. Node-RED's `:1880`) must go through its own server-side WebSocket client rather than connect from the browser.

The socket carries **five** kinds of server-to-client messages besides the tune / radio-config ones: JSON state updates (text), JSON power-action results (text), raw RCU LCD frames (binary), a JSON presence heartbeat (text) and JSON notices (text). Clients that don't care about RCU should ignore binary messages. Only a state has an `op_status` key, so a client can tell them apart by their keys and should ignore any it doesn't know.

### Server → Client

**1. Amplifier state (text JSON, broadcast on change or heartbeat):**

```json
{
  "model_id": "20K",
  "op_status": "Oper",
  "tx_status": "TX",
  "input": "1",
  "band": "80m",
  "tx_antenna": "1",
  "p_level": "H",
  "p_out": "1353",
  "p_out_avg": 742.0,
  "p_out_peak": 1353.0,
  "swr": "1.54",
  "aswr": "1.12",
  "voltage": "54.6",
  "drain": "27.3",
  "pa_temp": "26",
  "pa_temp_lower": "24",
  "pa_temp_combiner": "23",
  "temperature_unit": "C",
  "temperature_unit_auto": true,
  "warnings": "",
  "error": "",
  "tune_active": false,
  "alarm_event": {
    "at": 1798779086.7,
    "kind": "trip",
    "alarm": "",
    "warnings": [],
    "message": "CAT ERROR",
    "screen": ["CAT ERROR | Standby"]
  }
}
```

`model_id` is the amp's own ID code: `"13K"` (Expert 1.3K-FA), `"15K"` (1.5K-FA), `"15T"` (1.5K-FA Taurus) or `"20K"` (2K-FA). The web client uses it to set the page header, scale the power bar (1500 W vs 2000 W), and show the lower-heatsink + combiner temps that only the 2K-FA reports. Empty string = unknown/not yet received.

`p_out_avg` and `p_out_peak` are server-side derivations of `p_out` (floats, watts), added so clients can offer RAW / AVG / PEAK meter modes without each re-implementing the ballistics. `p_out_avg` is an EMA (α=0.15, ~1 s settle at the 25 Hz TX poll); `p_out_peak` is a peak-hold that pins the highest sample for ~2.5 s then decays back toward the live reading at a constant 600 W/s. Both reset (no smoothing/hold carried over) across an op/tx transition so a fresh transmission isn't dragged by the prior idle reading. **`p_out_peak` is a *sampled* peak, not true envelope PEP** — at 25 Hz any RF peak narrower than ~40 ms can be missed; it catches sustained voice/CW crests, not short spikes. Raw `p_out` is untouched, so existing consumers are unaffected.

`swr` / `aswr` are the amp's text: `" 0.00"` in receive, and `" inf "` from 31 up. `warnings` / `error` are the texts for the STATUS letters (`""` for none, `"WARNING x"` / `"ALARM x"` for a letter not in the table). `temperature_unit_auto` is `true` while `temperature_unit` is read off the amp's display, `false` when the config or `set_temp_unit` fixed it. `tune_active` is the front-panel TUNE LED.

`alarm_event` is the latest alarm or trip since the server started, kept until a newer one replaces it (`null` before the first), so a client can still show an alarm that was in STATUS for a moment. `kind` is `"alarm"` (an alarm letter came, possibly with a drop to STANDBY) or `"trip"` (the amp left OPERATE with no command from any client and the screen had a message); `at` is epoch seconds, `message` what the screen said beyond its fixed layout, `screen` the display lines seen (up to 4 screens, rows joined with ` | `). A drop to STANDBY is not a trip when a client sent OPERATE or OFF in the 5 s before (an OPERATE that put the amp *into* OPERATE doesn't count) or TUNE in the 20 s before, when the TUNE LED is on, in the first 30 s after the amp came on, or when the amp stops answering (switched off). A drop with no alarm and no message on the screen is only logged, as it is most likely the front-panel key. Rules from [danweecc/SPE-dash](https://github.com/danweecc/SPE-dash).

**2. Power action result (text JSON, sent after `power_on` / `power_off`):**

```json
{
  "power_result": "power_on",
  "status": "ok"
}
```

`status` is `"ok"` on success, `"error"` on failure (check server logs for details).

**3. RCU LCD frame (binary, broadcast whenever the amp display changes):**

The payload is the raw bytes **after** the `AA AA AA 6A` sync+marker — i.e. the content portion of the RCU frame only. Decoding this into a pixel buffer is client-specific; see MacExpert's `RCUFrameDecoder.swift` for a reference implementation.

**4. Presence heartbeat (text JSON, every `polling.presence_heartbeat` seconds, default 5, and once at connect):**

```json
{
  "heartbeat": true,
  "serial": "up",
  "ts": 1794869632.2,
  "clients": 2
}
```

`serial` says whether the **amplifier is replying**, not whether the USB cable is plugged in: `"up"` if a state frame or an RCU frame arrived within `polling.amp_alive_threshold` seconds (default 3), else `"down"`. The USB-serial port stays open while the amp is powered off, so this is the only message that tells a client the amp is off.

**5. Notice (text JSON, when the server has something to tell the operator):**

```json
{
  "amp_notice": "OPERATE refused: the amp stayed in STANDBY",
  "level": "warning",
  "ts": 1798779086.7
}
```

Sent by the OPERATE failsafe (below): `"info"` when it pressed DISPLAY to leave a SET menu and sent OPERATE again, `"warning"` when the amp still stayed in STANDBY.

**Use `serial` for your ON/OFF indication, not the arrival of a state message.** A client that shows "amp on" whenever it holds a state will show a false ON after the amp is switched off, and a power *toggle* built on that will send `power_off` when the operator wants `power_on`.

**At connect** the server sends a new client:

- amp replying: the current state (message 1), then a heartbeat with `"serial": "up"`;
- amp silent: only a heartbeat with `"serial": "down"`. The last state the amp reported is **not** replayed (it was, up to and including v3.0.3).

### Client → Server

Clients send bare command names as WebSocket text messages. The server dispatches:

- `power_on` → `PowerController.power_on()` (DTR hardware toggle)
- `power_off` → `PowerController.power_off()` (serial command `0x0A`)
- Everything else → `SerialHandler.send_command()` → serial write

**Full command list:**

| Command        | Action                          |
|----------------|---------------------------------|
| `power_on`     | Power ON via DTR toggle         |
| `power_off`    | Power OFF via serial cmd 0x0A   |
| `oper`         | Toggle Operate/Standby. From STANDBY it goes through the failsafe: if the amp is still in STANDBY after 2.5 s and its display shows a SET menu, the server presses DISPLAY once, waits 0.8 s and sends OPERATE once more; if it still doesn't take, every client gets the notice "OPERATE refused: the amp stayed in STANDBY". A second `oper` during that check is ignored (it's a toggle). Not during a tune, and never for a press to STANDBY. From danweecc/SPE-dash |
| `antenna`      | Cycle TX antenna                |
| `input`        | Toggle input port               |
| `tune`         | Start ATU tuning                |
| `power_level`  | Toggle power level (L/M/H)      |
| `band_up`      | Band up                         |
| `band_dn`      | Band down                       |
| `l_plus`       | ATU inductance +                |
| `l_minus`      | ATU inductance −                |
| `c_plus`       | ATU capacitance +               |
| `c_minus`      | ATU capacitance −               |
| `display`      | Toggle display                  |
| `cat`          | CAT mode                        |
| `left`         | Menu navigation left            |
| `right`        | Menu navigation right           |
| `set`          | Menu enter/set                  |
| `rcu_on`       | Enable RCU LCD mirror stream    |
| `rcu_off`      | Disable RCU LCD mirror stream   |
| `backlight_on` | Backlight on                    |
| `backlight_off`| Backlight off                   |
| `set_temp_unit:auto` / `:C` / `:F` | Temperature unit: read off the amp's display, or fixed; applied live and written to the config file the server was started with |

> **Alias:** `gain` is kept as an alias for `power_level` for backward compatibility with the original OH2GEK client.

**Radio tune/sweep commands** (when `radio.kind` is `flex` or `tci` — see [Orchestrated TUNE and Band Sweep](#orchestrated-tune-and-band-sweep)):

| Command | Action |
|---|---|
| `radio_connect` | Open the rig connection (on Sweep-menu open). Idempotent. (`flex_connect` alias.) |
| `radio_disconnect` | Close it (on idle Sweep-menu close). Ignored mid-tune. (`flex_disconnect` alias.) |
| `tune_single` | One ATU tune at the rig's current freq, result checked, up to 3 tries |
| `tune_band:<band>` | Sweep the manual's sub-bands. The radio's current band rules — the payload band (e.g. `tune_band:20m`, or `auto`) is only trusted when the rig's band can't be read. Amp auto-STBY'd, OPERATE restored after |
| `tune_stop` | Abort an in-progress tune/sweep (always drops the carrier) |
| `get_config` | Reply with the current radio config (`config_event:"radio"`) |
| `set_radio_config:<json>` | Switch/edit the active radio live + persist (see [`docs/CLIENT_RADIO_CONFIG.md`](docs/CLIENT_RADIO_CONFIG.md)) |

Progress streams back as `{"tune_event": <phase>, "tune_message": <text>, "ts": <t>}` — see the linked section for the full phase vocabulary, including the `RADIO_CONNECTING` / `RADIO_CONNECTED` / `RADIO_DISCONNECTED` connection-lifecycle phases.

### Example: JavaScript Client

```javascript
const ws = new WebSocket("ws://<pi>:8888/ws");

ws.onmessage = (evt) => {
  if (typeof evt.data === "string") {
    const msg = JSON.parse(evt.data);
    if (msg.power_result) { /* handle power action result */ }
    else                  { /* handle state update */ }
  } else {
    // Binary message = RCU LCD frame.
    // evt.data is a Blob; convert to ArrayBuffer to decode.
    evt.data.arrayBuffer().then(buf => renderRCU(new Uint8Array(buf)));
  }
};

ws.send("oper");        // toggle Operate
ws.send("band_up");     // band up
ws.send("power_off");   // power OFF via 0x0A
```

## HTTP: `GET /api/update`

The dashboard's new-release banner reads the server's cached release check from this endpoint — the browser never calls GitHub itself, and the endpoint never waits on GitHub either:

```json
{
  "enabled": true,
  "current": "3.0.0",
  "update_available": true,
  "latest": "v3.1.0",
  "html_url": "https://github.com/vu2cpl/spe-remote/releases/tag/v3.1.0",
  "update_command": "git pull --ff-only && sudo systemctl restart spe-remote",
  "checked_at": 1791481827.7
}
```

`update_available` stays `false` (and `latest` / `html_url` `null`) until a check finds a newer release; the first check runs about a minute after start. `checked_at` is the time of the last *successful* check (`null` until one succeeds); a failed check changes nothing here and is retried an hour later. Other clients (MacExpert, Node-RED) can poll it the same way. No auth — LAN-only, like the WebSocket.

## Troubleshooting

| Problem | Solution |
|---------|----------|
| `Serial error: [Errno 2] No such file` | Check serial port path in `config.yaml` |
| `Permission denied: /dev/ttyUSB0` | Add user to dialout group: `sudo usermod -aG dialout $USER` then re-login |
| Web page not loading | Check firewall: `sudo ufw allow 8888/tcp` |
| Gauges not updating | Check browser console for WebSocket errors |
| Multiple `/dev/ttyUSBx` devices | Use `/dev/serial/by-id/...` path instead |
| Power ON not working | Check FTDI USB-serial adapter supports DTR — verify with `dmesg` |
| "POWER SWITCH HELD BY REMOTE" | Normal when DTR is held high after power on |
| Amp shows `serial:"down"` while it is on, and `dmesg` has `ftdi_sio ttyUSB…: usb_serial_generic_read_bulk_callback - urb stopped: -32` | The USB read stalled: the port stays open but no bytes arrive. Since 2026-11-15 the stall watchdog reopens the port after `polling.stall_reopen` s (log: `No bytes from the amp … reopening the serial port … (DTR=… RTS=… kept)`) and the amp comes back by itself. On older versions, restart the service with the amp in STANDBY or off |
| Dashboard, apps and the TCP pass-through all freeze during TX and only a restart helps; `dmesg` has `ftdi_sio ttyUSB…: …write_bulk_callback - urb stopped: -32` | The USB write side stalled under RF and an older version waited for it forever. Since 2026-12-06 writes never wait: the log shows `Serial output stuck: N bytes to the amp unsent for 2 s (USB write stalled); reopening the serial port … (DTR=… RTS=… kept)` and the amp comes back by itself. RF getting into the USB (often through another USB device's cable) is the cause, so fix that too |
| Logs show "Suppressed spurious USB-serial poll glitch" | Harmless — the kernel lies about poll readiness on USB-serial; the reader thread handles it |
| RCU frames never arrive | Check the companion client actually reads binary WebSocket messages; the browser dashboard doesn't |
| Server doesn't exit on Ctrl+C | Should never happen with the new shutdown handler — if it does, check for a hung serial read and file an issue |
| MacExpert can't send commands | Verify `wsCommandName` enum in Swift matches `COMMANDS` keys in `spe/protocol.py` |
| Raw-TCP app connects but gets no data | Expected while the amp is off: requests go unanswered then. Otherwise check the app is in **raw** mode (not telnet / RFC 2217), the log has `Raw TCP pass-through listening on …` (`tcp.enabled: true`) and no `Raw TCP: refusing …` (raise `tcp.max_clients`), and the firewall allows the port (`sudo ufw allow 4002/tcp`) |
| New-release banner never shows | It only appears when GitHub has a release newer than the running version. Check `updates.check` isn't `false` and the version has no `dev` in it (development versions never check by themselves), `curl http://<pi>:8888/api/update`, and set `logging.level: DEBUG` to see the `Update check` lines (a failed check is only logged at DEBUG, and retried an hour later) |

## Credits

- **Original script**: [OH2GEK](https://github.com/oh2gek/SPE-1.3-2K-FA-Remote-server) — Python 2 server with WebSocket interface for SPE amplifiers
- **Modernized version**: VU2CPL — Python 3 port with async I/O, multi-client support, power on/off, full SPE protocol, RCU LCD mirror, threaded serial reader, built-in web client, and responsive UI
- **Native macOS companion app**: MacExpert — Swift client that decodes RCU binary frames to render a pixel-accurate LCD mirror, shares the WebSocket command contract with the bundled web client
- **Raw-TCP pass-through**: Vinod VU3ESV/LB9KJ — the design follows his raw-TCP emulation in [VU3ESV/LP-100A-Server#4](https://github.com/VU3ESV/LP-100A-Server/pull/4)
- **Contributions**: Vinod VU3ESV/LB9KJ — the interactive configurator and update flow, Flex on-demand connect, multi-radio SunSDR/TCI tune, the cross-origin WebSocket fix, the Caddy TLS guide, the raw-TCP pass-through and the write-stall freeze fix (PRs #1–#8)
- **Display findings and ideas**: [danweecc/SPE-dash](https://github.com/danweecc/SPE-dash) (MIT) — the SET-menu indicator bit and the OPERATE failsafe, the °C / °F glyph on the home screen, the alarm latch and trip-capture rules, the `15T` ID, warning `2`, ` inf ` SWR, and the idea of sound alerts and an OPERATE key on the dashboard. SPE-dash in turn credits spe-remote and VU3ESV's fork for RCU_ON and the TUNE LED bit
- **Protocol reference**: SPE Application Programmer's Guide Rev 1.1 for Expert 1.3K-FA / 2K-FA (RCU commands reverse-engineered from KTerm)

## License

MIT License — see [LICENSE](LICENSE) for details.
