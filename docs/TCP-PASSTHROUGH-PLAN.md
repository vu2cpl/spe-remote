# Raw-TCP pass-through of the amp's serial protocol: implementation brief

**For:** the session implementing this in `spe-remote`. Read `handover.md` first; it is the source of truth for this repo's invariants, deploy rules and release checklist. This brief points into it rather than repeating it.
**Written:** 2026-12-06, from the LP-100A-Server work that proved the pattern ([VU3ESV/LP-100A-Server#4](https://github.com/VU3ESV/LP-100A-Server/pull/4)).
**Closes:** handover "Open threads → ser2net-compatible TCP shim for AetherSDR".

## Goal

An application written for a directly attached SPE Expert (AetherSDR in ser2net mode, SPE's own Windows software through a virtual COM port, a Mac app through a virtual port pair) connects to `host:4002`. It speaks the amp's own binary protocol there. spe-remote stays the only process that opens the serial port, and every WebSocket client keeps working unchanged.

## The design in one line: answer from cache, forward intent, never bytes

The TCP client never reaches the wire. Each packet it sends is classified, and the server acts on what it means:

| Client sends | Server does |
|---|---|
| `55 55 55 01 90 90` (REQUEST) | **Answer from cache:** write the last clean CSV frame **verbatim** (all 76 bytes on a live 1.5K-FA, `AA AA AA 43` … checksum `2C 0D 0A`) if the amp is alive. Otherwise stay **silent**. Never forwarded. |
| `55 55 55 01 80 80` / `… 81 81` (RCU_ON / RCU_OFF) | Set / clear this client's RCU subscription. Never forwarded: the server's 0.5 s RCU ticker owns RCU. |
| Any other packet whose 6 bytes equal a value in `protocol.COMMANDS` | **Forward intent:** `serial_handler.send_command(<name>)`, the same queue WebSocket commands use. |
| Anything else (bad checksum, CNT ≠ 1, unknown code, telnet IAC bytes, noise) | Dropped; the framer resyncs on the next `55 55 55`. |

| Server sends unprompted | When |
|---|---|
| Each RCU frame **verbatim** (`AA AA AA 6A` + payload) | To RCU-subscribed clients, as the amp emits them |

Why each rule:

- **Answer from cache:** SPE replies carry no tag, so a second poller on the wire scrambles who gets which reply (handover open thread, blocker 1). Answering from cache removes the second poller. A client polling at 100 ms changes nothing on the wire, so the polling invariant ("No saturating the amp") holds. Clients see fresh data at the server's own cadence, `tx_interval` / `idle_interval` (5 Hz in TX, 1 Hz idle), with repeats in between.
- **Forward intent:** going through `send_command` serialises with polls and the RCU ticker on the existing queue and `_write_lock` (open-thread blocker 2 is already solved there).
- **Alive** means `min(last_state_age, last_rcu_age) < polling.amp_alive_threshold`. This is exactly the presence-heartbeat rule in `server.py`. The cached CSV frame is replayed even when it is older than the threshold, because STANDBY slows CSV while RCU keeps proving the amp is up.
- **Verbatim, not re-encoded:** the client gets the bytes the amp sent, so a client that works on the real amp works here, and any field we don't parse still arrives intact.
- **One reply per read:** several REQUESTs in one read (a client catching up after a network stall) get one frame. They would all get the same frame, and a burst of identical frames derails a parser expecting one per poll.
- **Power ON stays on the WebSocket** (`power_on` → `PowerController`). Raw TCP has no DTR line. See decision 2 for the RFC 2217 option.

## Steps

Each step ends on its completion criterion. Finish it before starting the next.

### 1. Branch from upstream

The clone's only remote is `fork` (VU3ESV/spe-remote). Add `upstream` = `https://github.com/vu2cpl/spe-remote.git`, fetch, and branch `feat/raw-tcp-passthrough` from `upstream/main`. Read `handover.md` in full and `git log --oneline -10`.

**Done when:** the branch sits on upstream main's tip and you can name the five "Architecture invariants" from the handover.

### 2. Capture raw frames in `SerialHandler` (`spe/serial_handler.py`)

- `_consume_csv_frame`: take `raw = bytes(self._buffer[:total])` before the `del`. Store it as `self._last_csv_raw` only when `parse_status` returns a state, so only clean frames are replayed. Expose it as the property `last_csv_frame` (`None` before the first frame).
- `_emit_rcu_frame(payload)`: add `add_rcu_listener(cb)` plus a list of raw listeners. Call each with `b"\xAA\xAA\xAA\x6A" + payload`, which is the exact frame: both `_consume_rcu_frame` (`[4:next_sync]`) and `_flush_open_rcu_frame` (`[4:]`) strip only those 4 bytes. Wrap each listener call in its own try/except.
- Leave `on_state_update`, `on_rcu_frame`, the poll, command and RCU loops, and the write path as they are.

**Done when:** a unit test feeds a synthetic CSV frame and an RCU frame through `_ingest_chunk`. The test proves that `last_csv_frame` and the listener's bytes equal the input byte for byte, and that a CSV frame failing `parse_status` leaves `last_csv_frame` unchanged.

### 3. New module `spe/tcp_passthrough.py`

- Serve with stdlib `asyncio.start_server`, not tornado, so the tests run without tornado. It shares the loop where `SerialHandler` callbacks run, so it reads `last_csv_frame` with no locks.
- Per-client packet framer: find `55 55 55`, read CNT, accept only CNT == 1 (every command in `protocol.COMMANDS` is single-byte), and check that CHK == DATA. Look the 6 bytes up in an inverse of `COMMANDS`. It has a `gain` alias of `power_level`, so map each packet to one name explicitly.
- Writes: `writer.write(frame)` then `await asyncio.wait_for(writer.drain(), 2)`. Close the client on timeout. For RCU fan-out, also close a client whose `transport.get_write_buffer_size()` grows past a small bound, so one stuck client never holds memory.
- `max_clients`: refuse (close) connections over the limit, and free the slot on disconnect.
- Logging: INFO on connect/disconnect, DEBUG per forwarded command, WARNING on a refused connection. This matches the repo's levels.
- `start()` / `stop()`. `stop()` closes the server and every client.

**Done when:** the module imports neither tornado nor PyYAML, and the tests in step 5 pass.

### 4. Config, wiring, docs

- `spe/config.py`: add a `TcpPassthroughConfig` (`enabled` false, `host` "0.0.0.0", `port` 4002, `max_clients` 4) read from an optional `tcp:` section. A missing section means disabled. Keep `tcp:` **out of the committed `config.yaml`** and out of `configtool.py`'s templates. That's the same treatment as `updates:`, for the same reason: the deployed `config.yaml` is tracked and rewritten in place (handover Recent work 1).
- `server.py`: when enabled, build it after `serial_handler`, register its RCU listener, start it on the loop, and stop it in `shutdown` / `finally` next to `serial_handler.stop()`.
- `README.md`: add a section covering:
  - the `tcp:` keys
  - the mapping table above
  - client setups (see Reference)
  - security: no authentication, it bypasses the Caddy login in `docs/REVERSE-PROXY.md`, and `power_off` (0x0A) is reachable through it
- `docs/generate_guide.py`: add the `tcp.*` rows. Regenerate the PDF only in a release commit (release checklist).

**Done when:** the server starts with the section absent, with `enabled: false` and with `enabled: true`. Only the last one listens on 4002 (`ss -ltn '( sport = :4002 )'`).

### 5. Tests: `tests/test_tcp_passthrough.py`

House style: a plain script, run as `python3 tests/<file>.py`, with a `check(label, cond, detail)` helper and a final `ALL PASS`. No hardware, tornado, PyYAML or pyserial. Stub them through `sys.modules` as `tests/test_tune_orchestrator_harness.py` does, and use a fake handler exposing `last_csv_frame`, `last_state_age`, `last_rcu_age`, `send_command` and `add_rcu_listener`. Cases:

1. REQUEST → exactly the cached frame's bytes.
2. Three REQUESTs in one write → one frame.
3. No frame yet → silent. Amp not alive (both ages ≥ threshold) → silent. Alive with a CSV frame older than the threshold but fresh RCU → the frame.
4. Every `COMMANDS` packet → one `send_command(<name>)`. REQUEST, RCU_ON and RCU_OFF never reach `send_command`.
5. Bad checksum, CNT 2, an unknown code, telnet `FF FB 2C`, and random noise → nothing forwarded. A valid packet right after noise is still forwarded (resync).
6. RCU: a subscribed client gets the frame verbatim, an unsubscribed one gets nothing, and after RCU_OFF it stops.
7. `max_clients`: the extra connection is closed, and the slot frees after a disconnect.
8. `stop()` closes the clients and returns.

**Done when:** the new file and the step-2 test print ALL PASS, and all six existing `tests/test_*.py` still print ALL PASS.

### 6. Live check, read-only

Only on a Pi you are cleared to restart, with the amp in STANDBY or off and nobody on the air. Confirm that first with a listen-only WebSocket read, as handover "Releases → v3.0.1" describes. Send **only** REQUEST and RCU_ON. Every other code acts on the amp: 0x0D toggles OPERATE, 0x09 starts the ATU, and 0x0A powers it off.

```sh
printf '\x55\x55\x55\x01\x90\x90' | nc -w 1 <pi> 4002 | xxd
# expect 76 bytes: aaaa aa43 … 2c0d 0a
```

**Done when:** a frame comes back byte-exact, the web dashboard still updates, the journal shows the TCP client connect and disconnect with no serial warnings, and the amp's state is unchanged.

### 7. Hand off

Open the PR from `fork/feat/raw-tcp-passthrough` to `vu2cpl/spe-remote` `main`. Add a "Recent work" entry to `handover.md` and replace the open-thread item with a pointer to it. Leave `__version__` alone unless Manoj is cutting a release (release checklist).

**Done when:** the PR is open with the step-5 test output and the step-6 capture in its description, and the decisions below are answered or listed in it as open.

## Decisions for Manoj

Answered in the review of vu2cpl/spe-remote#7 (2026-12-07): (1) `tcp.allow_power_off`, default off, other commands at WebSocket parity; (2) later; (3) refuse OPERATE / TUNE from TCP while a tune runs; (4) 4002 is fine. The README section "Raw TCP Pass-through" describes what was built and supersedes this brief where they differ.

Put these in the PR rather than guessing:

1. **Control over TCP.** WebSocket clients can send every command today, including `power_off`. Should TCP have the same reach, or a `tcp.allow_control` / `tcp.allow_power_off` switch? Recommend parity, with `allow_power_off` defaulting to false: a raw client is less trusted than the dashboard.
2. **Power ON over TCP.** v1 has none. An RFC 2217 subset (what AetherSDR uses for the DTR pulse) could map a client's DTR sequence to one `PowerController.power_on()` call. Never mirror the line state: DTR held high shows "POWER SWITCH HELD BY REMOTE". Recommend leaving it for later.
3. **Commands during an orchestrated tune or sweep.** The WebSocket doesn't block them (`websocket_handler.on_message` → `send_command`). Should TCP keep parity, or refuse OPERATE / TUNE while `tune_orchestrator.is_running`?
4. **Port.** 4002 keeps clear of the LP-100A server's 4001 if both run on one Pi.

## Reference

### Wire format

The code is the source of truth: `spe/protocol.py` (command packets, `COMMANDS`) and the `SerialHandler` docstring plus `_consume_csv_frame` / `_consume_rcu_frame` (response framing). In brief:

- **Command:** `55 55 55 CNT DATA CHK`. Every command here has CNT 1 and CHK = DATA.
- **CSV status:** `AA AA AA 43` + 67 data bytes + 2 checksum bytes + `, CR LF` (`2C 0D 0A`) = 76 bytes on a live 1.5K-FA (a frame ending in plain `CR LF`, 75 bytes, is also taken). Sent only in reply to REQUEST.
- **RCU LCD frame:** `AA AA AA 6A` + a variable payload, ending at the next sync or after a quiet period. Sent while RCU is on.

### The LP-100A implementation to mirror

The same pattern in Go, all in [PR #4](https://github.com/VU3ESV/LP-100A-Server/pull/4) (local: `~/Projects/LP-100A-Server`):

- `internal/rawtcp/server.go`: per-connection read loop, burst coalescing, silence when stale, write deadline, client slots, clean shutdown.
- `internal/meter/serial.go`: `storeFrame` / `LastFrame`, the verbatim cache.
- `internal/rawtcp/server_test.go`: the test list the step-5 list is modelled on.

### Client setups to document

- **AetherSDR:** its SPE settings, ser2net mode, `host:4002`, **raw**. In telnet / RFC 2217 mode it sends negotiation the framer drops, and it may wait for replies that never come.
- **Windows apps:** a virtual COM port driver mapping the port to a TCP client (com0com + hub4com, HW Virtual Serial Port), in raw mode.
- **macOS apps:** a Virtual Serial Port Controller pair bridged by SDC COM-Spider in **TCP-C** mode. It's tested end to end for the LP-100A: [README "macOS: virtual port pair + SDC COM-Spider"](https://github.com/VU3ESV/LP-100A-Server/blob/feat/raw-tcp-emulation/README.md#macos-virtual-port-pair--sdc-com-spider). Three gotchas carry over:
  - Port B's type is chosen in the port list (TCP-C; *N/A* leaves it unconnected).
  - «as Server» routes replies; it does not make a TCP server.
  - Leave *Send DTR/RTS to* unticked. For the SPE this also means a client app's DTR power-on never reaches the amp, so power on from the dashboard.
