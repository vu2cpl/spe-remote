#!/usr/bin/env python3
"""Alarm latch and trip log (spe/trip_watch.py), alone and inside
SerialHandler (the capture timer and the state that goes out after it).

    python3 tests/test_trip_watch.py     # no hardware, no dependencies

pyserial and spe.config (PyYAML) are stubbed out. Rules from
danweecc/SPE-dash; see the module docstring.
"""
import asyncio
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_serial = types.ModuleType("serial")
_serial.SerialException = type("SerialException", (OSError,), {})
_serial.Serial = object
_tools = types.ModuleType("serial.tools")
_list_ports = types.ModuleType("serial.tools.list_ports")
_serial.tools = _tools
_tools.list_ports = _list_ports
_cfg = types.ModuleType("spe.config")
_cfg.SerialConfig = object
_cfg.PollingConfig = object
sys.modules.update({
    "serial": _serial,
    "serial.tools": _tools,
    "serial.tools.list_ports": _list_ports,
    "spe.config": _cfg,
})

import spe.serial_handler as sh  # noqa: E402
import spe.trip_watch as tw  # noqa: E402
from spe.protocol import AmplifierState  # noqa: E402
from spe.trip_watch import TripWatch  # noqa: E402

FAILURES = []


def check(label, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


def screen(rows, byte4=0xF8):
    """A 367-byte display payload: header, then 8 rows of 40 characters
    (ASCII minus 0x20), then the reverse-video bytes."""
    text = bytearray(320)
    for r, line in rows.items():
        enc = bytes(ord(c) - 0x20 for c in line.ljust(40)[:40])
        text[r * 40:(r + 1) * 40] = enc
    return bytes([0x01, 0x95, 0xFE, 0x01, byte4]) + bytes(text) + bytes(42)


STANDBY = screen({1: "   EXPERT 1.5K-FA", 2: "   Solid State",
                  3: "   Fully Automatic", 4: "      Standby"})
CAT_ERROR = screen({2: "      CAT ERROR", 4: "      Standby"})


def state(op="Oper", warning="", alarm=""):
    return AmplifierState(op_status=op, warnings=warning, error=alarm)


def watch():
    w = TripWatch(wall_clock=lambda: 1767225600.0)
    w.note_alive_start(0.0)
    return w


def drop(w, at, warning="", alarm="", led=False, screen_payload=STANDBY):
    """In OPERATE from 40 s, screen shown, then STANDBY at ``at``."""
    w.on_screen(screen_payload, False, 39.0)
    w.on_state(state("Oper"), 40.0, False)
    return w.on_state(state("Stby", warning, alarm), at, led)


# --- alarm latch -------------------------------------------------------------
w = watch()
changed, _ = w.on_state(state("Oper", alarm="SWR EXCEEDING LIMITS"), 50.0, False)
check("a new alarm becomes the event", changed and w.event["kind"] == "alarm"
      and w.event["alarm"] == "SWR EXCEEDING LIMITS", str(w.event))
check("event has the wall-clock time", w.event["at"] == 1767225600.0)
changed, _ = w.on_state(state("Oper"), 51.0, False)
check("kept after the letter clears", not changed and w.event["alarm"]
      == "SWR EXCEEDING LIMITS")
changed, _ = w.on_state(state("Oper", alarm="INPUT OVERDRIVING"), 52.0, False)
check("a newer alarm replaces it", changed and w.event["alarm"] == "INPUT OVERDRIVING")

# --- trip with a message on the screen ----------------------------------------
w = watch()
_, started = drop(w, 50.0)
check("unexplained drop starts a capture", started and w.capturing)
w.on_screen(CAT_ERROR, False, 50.5)
check("not finished before the capture time", not w.finish(52.0, True)
      and w.capturing)
check("finished after it", w.finish(53.1, True) and not w.capturing)
check("trip event names CAT ERROR", w.event and w.event["kind"] == "trip"
      and w.event["message"] == "CAT ERROR", str(w.event))
check("screens kept", w.event["screen"] == ["CAT ERROR | Standby"],
      str(w.event["screen"]))

# --- drops that are explained -------------------------------------------------
w = watch()
w.note_command("oper", 49.0)
_, started = drop(w, 50.0)
check("client OPERATE (to STANDBY) explains the drop", not started)

w = watch()
w.note_command("oper", 39.9)                 # the key that put it in OPERATE
_, started = drop(w, 43.0)
check("OPERATE that put it in OPERATE doesn't explain a drop 3 s later", started)

w = watch()
w.note_command("power_off", 48.0)
_, started = drop(w, 50.0)
check("OFF explains the drop", not started)

w = watch()
w.note_command("tune", 35.0)
_, started = drop(w, 50.0)
check("TUNE 15 s before explains the drop", not started)

w = watch()
_, started = drop(w, 50.0, led=True)
check("TUNE LED on explains the drop", not started)

w = TripWatch()
w.note_alive_start(30.0)
_, started = drop(w, 50.0)
check("drop 20 s after the amp came on is only logged", not started)

w = watch()
w.on_state(state("Oper"), 40.0, False)
w.note_alive_start(45.0)                     # amp was off in between
w.note_alive_start(0.0)
_, started = w.on_state(state("Stby"), 50.0, False)
check("no trip across an off period", not started)

# --- captures that report nothing ---------------------------------------------
w = watch()
drop(w, 50.0)
w.on_screen(CAT_ERROR, False, 50.5)
check("amp silent at the end: switched off, no event",
      not w.finish(53.1, False) and w.event is None)

w = watch()
drop(w, 50.0)
w.on_screen(STANDBY, False, 50.5)
check("no alarm, no message: logged, no event",
      not w.finish(53.1, True) and w.event is None)

w = watch()
drop(w, 50.0)
w.on_screen(CAT_ERROR, True, 50.5)           # TUNE from the front panel
check("TUNE LED during the capture cancels it", not w.capturing
      and not w.finish(53.1, True) and w.event is None)

# --- alarm just before the drop -----------------------------------------------
w = watch()
w.on_screen(STANDBY, False, 39.0)
w.on_state(state("Oper"), 40.0, False)
w.on_state(state("Oper", alarm="AMPLIFIER PROTECTION"), 48.5, False)
check("alarm latched at once", w.event["kind"] == "alarm")
_, started = w.on_state(state("Stby", warning="SWR ANTENNA"), 50.0, False)
w.on_screen(CAT_ERROR, False, 50.5)
check("capture started", started)
check("trip with the alarm 1.5 s before is an alarm event",
      w.finish(53.1, True) and w.event["kind"] == "alarm"
      and w.event["alarm"] == "AMPLIFIER PROTECTION"
      and w.event["warnings"] == ["SWR ANTENNA"]
      and w.event["message"] == "CAT ERROR", str(w.event))

w = watch()
w.on_state(state("Oper"), 40.0, False)
w.on_state(state("Oper", alarm="AMPLIFIER PROTECTION"), 45.0, False)
w.on_state(state("Oper"), 45.5, False)
drop(w, 50.0)
w.on_screen(STANDBY, False, 50.5)
check("alarm 5 s before the drop is not its cause",
      not w.finish(53.1, True) and w.event["at"] and w.event["message"] == "")


# --- inside SerialHandler ----------------------------------------------------
def csv_frame(op="S", tx="R", warning="N", alarm="N") -> bytes:
    line = (f",15K,{op},{tx},A,1,03,1a,0r,L,0000, 0.00, 0.00,38.5, 0.0,"
            f" 28,000,000,{warning},{alarm},")
    payload = line.encode("ascii").ljust(67, b" ")
    chk = sum(payload)
    return (b"\xAA\xAA\xAA\x43" + payload
            + bytes([chk & 0xFF, chk >> 8 & 0xFF]) + b",\r\n")


async def handler_trip():
    tw.CAPTURE_S = sh.CAPTURE_S = 0.2
    states = []
    h = sh.SerialHandler(
        serial_config=SimpleNamespace(port="/dev/null", baudrate=115200,
                                      debug_raw_log=""),
        polling_config=SimpleNamespace(stall_reopen=15.0, tx_interval=0.2,
                                       idle_interval=1.0),
        on_state_update=states.append,
    )
    h._loop = asyncio.get_running_loop()

    def rcu(payload):
        h._ingest_chunk(b"\xAA\xAA\xAA\x6A" + payload + b"\xAA\xAA\xAA\x6A")
        h._buffer.clear()

    h._ingest_chunk(csv_frame("O"))
    h.trip_watch._alive_since -= 60          # the amp came on a minute ago
    rcu(STANDBY)
    h._ingest_chunk(csv_frame("S"))
    rcu(CAT_ERROR)
    check("handler started a capture", h.trip_watch.capturing)
    await asyncio.sleep(0.15)
    rcu(CAT_ERROR)                           # frames keep coming
    await asyncio.sleep(0.2)
    check("capture ended on its timer", not h.trip_watch.capturing)
    last = states[-1]
    check("state sent again with the trip event",
          last.alarm_event and last.alarm_event["message"] == "CAT ERROR",
          str(last.alarm_event))
    n = len(states)
    h._ingest_chunk(csv_frame("S"))
    check("later states carry the event",
          len(states) == n + 1 and states[-1].alarm_event["kind"] == "trip")

    # A client's OPERATE (through send_command) explains the next drop.
    h._port = object()                       # _enqueue drops without a port
    h._ingest_chunk(csv_frame("O"))
    h.send_command("oper")
    h._ingest_chunk(csv_frame("S"))
    check("send_command's OPERATE is seen: no capture",
          not h.trip_watch.capturing)

    # Amp switched off during a capture: the timer still ends it.
    h.trip_watch._cmd_at["oper"] -= 10       # that OPERATE is long ago
    h._ingest_chunk(csv_frame("O"))
    h._ingest_chunk(csv_frame("S"))
    rcu(CAT_ERROR)                           # would make a trip event...
    check("second drop starts a capture", h.trip_watch.capturing)
    before = h.trip_watch.event
    # ...but then nothing comes. (Relative to now: Python 3.9 on macOS
    # starts time.monotonic() near 0.)
    h._last_state_at = h._last_rcu_at = time.monotonic() - 100
    await asyncio.sleep(0.35)
    check("silent amp: capture ended on its timer, event unchanged",
          not h.trip_watch.capturing and h.trip_watch.event is before)


asyncio.run(handler_trip())

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
