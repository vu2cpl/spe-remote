#!/usr/bin/env python3
"""Reading the amp's input and CAT type off its home screen
(spe/protocol.py parse_home_screen), and SerialHandler.flex_input, which
remembers the input shown with CAT FLEX.

    python3 tests/test_home_screen.py     # no hardware, no dependencies

pyserial and spe.config (PyYAML) are stubbed out.
"""
import sys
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

from spe.protocol import parse_home_screen  # noqa: E402
from spe.serial_handler import SerialHandler  # noqa: E402

FAILURES = []


def check(label, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


# A real frame: EXPERT 1.5K-FA in STANDBY, input 1, 40m, CAT FLEX
# (noderedpi4, 2026-12-23).
HOME = bytes.fromhex(
    "0195fe01f8b0b1b2b3b3b3b3b4b5b3b6b7b3b8b9bab3b3b3b89f9f9f9f9f9f9f9f9f"
    "9f9f9f9f9f9f9f9f9f9fa2bbbcbdbebebebfc0c1c2c3c1c2c4c5c2c2c2c2c6000000"
    "25383025323400110e152b0d26210000a1c7c8c9c9c9c9cac6c2cbccc2cdcecfcfcf"
    "cfd0c2000000334f4c49440033544154450000000000a1d1d2d2d2d2d3d4c2d5d6d2"
    "d7d8d9d2d2d2dadbc200000026554c4c59002155544f4d4154494300a1dcbebebebe"
    "bedddedfbebebebebebe003354414e44425900a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0"
    "a38d8d8d8e8d8d8d8d8e8d8d8d8e8d8d8d8e8d8d8d8d8d8e8d8d8d8d8d8e8d8d8d8d"
    "8d8e8d8d8d8d8d292e008f22212e248f212e348f222e2b8f00232134008f002f3534"
    "008f00333732008f0034252d300011008f0012104d8f0012008f0021008f262c2538"
    "008f002c2f37008f0d0d0e0d0d8f001219aa23000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000001792"
)


def lcd(text):
    """Text as the display carries it: ASCII minus 0x20."""
    return bytes(ord(c) - 0x20 for c in text)


def screen(port, cat):
    """HOME with another input and CAT type in the value row."""
    at = HOME.index(lcd("FLEX "))
    row = at - 17
    out = bytearray(HOME)
    out[row:row + 3] = lcd(f" {port} ")
    out[at:at + 5] = lcd(cat.ljust(5))
    return bytes(out)


check("real frame", parse_home_screen(HOME) == ("1", "FLEX"),
      str(parse_home_screen(HOME)))
check("input 2, KEN", parse_home_screen(screen(2, "KEN")) == ("2", "KEN"),
      str(parse_home_screen(screen(2, "KEN"))))
check("blank screen", parse_home_screen(bytes(367)) is None)
check("empty frame", parse_home_screen(b"") is None)
check("cut inside the value row",
      parse_home_screen(HOME[:HOME.index(lcd("FLEX "))]) is None)
check("no input number", parse_home_screen(screen(" ", "FLEX")) is None)


handler = SerialHandler(
    serial_config=SimpleNamespace(port="/dev/null", baudrate=115200,
                                  debug_raw_log=""),
    polling_config=SimpleNamespace(stall_reopen=15.0, tx_interval=0.2,
                                   idle_interval=1.0),
    on_state_update=lambda s: None,
)


def feed(payload):
    """One display frame, closed by the next frame's sync bytes."""
    handler._ingest_chunk(b"\xAA\xAA\xAA\x6A" + payload + b"\xAA\xAA\xAA\x6A")
    handler._buffer.clear()


check("not known at start", handler.flex_input is None)
feed(screen(2, "KEN"))
check("another CAT type teaches nothing", handler.flex_input is None)
feed(HOME)
check("CAT FLEX on input 1", handler.flex_input == "1", str(handler.flex_input))
feed(screen(2, "KEN"))
check("kept while the amp is on input 2", handler.flex_input == "1")
feed(bytes(367))
check("kept while another screen shows", handler.flex_input == "1")
feed(screen(2, "FLEX"))
check("Flex moved to input 2", handler.flex_input == "2", str(handler.flex_input))

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
