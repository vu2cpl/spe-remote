#!/usr/bin/env python3
"""Reading the amp's display frames (spe/protocol.py): input and CAT type
off the home screen (parse_home_screen) and SerialHandler.flex_input,
which remembers the input shown with CAT FLEX; the °C / °F unit
(home_screen_temp_unit) and SerialHandler's auto unit; the SET-menu test
(menu_page_open) and SerialHandler.last_menu_open; the screen text kept
for the trip log (screen_lines / screen_message). Also the STATUS decoding
gaps from SPE-dash: the 15T model ID and unknown warning / alarm letters.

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

from spe.protocol import (  # noqa: E402
    parse_home_screen, home_screen_temp_unit, menu_page_open,
    screen_lines, screen_message, parse_status,
)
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


# A real frame: the same amp in OPERATE, 40m, 28°C, RX (noderedpi4,
# 2027-01-01, read through the raw-TCP port).
OPER = bytes.fromhex(
    "0195fe01e80000000000000010000000111215000012151000001317150000151010"
    "00000000000000000000003021002f35340081828282828382828282838282828283"
    "82828282840000000000100037005045500000000000000010000011120e15000012"
    "15000013170e15000015100000000000000000000000002900302100000081828282"
    "8283828282828382828282838282828284000000100e100021000000000000000000"
    "00000000000000000000000000000000000000000000000000000000000000000000"
    "008d8d8d8e8d8d8d8d8e8d8d8d8e8d8d8d8e8d8d8d8d8d8e8d8d8d8d8d8e8d8d8d8d"
    "8d8e8d8d8d8d8d292e008f22212e248f212e348f222e2b8f00232134008f002f3534"
    "008f00333732008f0034252d300011008f0014104d8f0011008f0021008f262c2538"
    "008f002c2f37008f0d0d0e0d0d8f001218aa23000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000006040"
)

TEXT_AT, COLS = 5, 40     # screen text: payload byte 5, 8 rows of 40


def with_byte4(payload, value):
    out = bytearray(payload)
    out[4] = value
    return bytes(out)


def with_rows(payload, rows):
    """payload with the given 0-based rows replaced by text (padded)."""
    out = bytearray(payload)
    for r, text in rows.items():
        at = TEXT_AT + r * COLS
        out[at:at + COLS] = lcd(text.ljust(COLS)[:COLS])
    return bytes(out)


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


# --- °C / °F from the home screen -----------------------------------------
check("unit °C on the STANDBY screen", home_screen_temp_unit(HOME) == "C",
      str(home_screen_temp_unit(HOME)))
check("unit °C on the OPERATE screen", home_screen_temp_unit(OPER) == "C",
      str(home_screen_temp_unit(OPER)))
at = HOME.index(bytes([0xAA, 0x23]))
HOME_F = HOME[:at + 1] + bytes([0x26]) + HOME[at + 2:]
check("unit °F", home_screen_temp_unit(HOME_F) == "F",
      str(home_screen_temp_unit(HOME_F)))
check("no unit off the home screen", home_screen_temp_unit(bytes(367)) is None)
no_glyph = HOME[:at] + lcd("9C") + HOME[at + 2:]
check("no unit without the degree glyph", home_screen_temp_unit(no_glyph) is None)

# --- SET menu page ----------------------------------------------------------
# A menu page: the home table gone, byte 4 bit 0x20 clear (D8, as SPE-dash
# captured on a 1.3K-FA).
MENU = with_byte4(with_rows(HOME, {6: "  SETUP  MANUAL TUNE", 7: ""}), 0xD8)
check("STANDBY screen (F8) is no menu", not menu_page_open(HOME))
check("OPERATE screen (E8) is no menu", not menu_page_open(OPER))
check("menu page (D8, no home table) is a menu", menu_page_open(MENU))
check("bit clear but home table shown: no menu (guard)",
      not menu_page_open(with_byte4(HOME, 0xD8)))
check("bit set on another screen: no menu",
      not menu_page_open(with_byte4(MENU, 0xF8)))
check("short frame: no menu", not menu_page_open(b"\x01\x95"))

# --- screen text for the trip log -------------------------------------------
check("STANDBY screen lines", screen_lines(HOME) == [
    "EXPERT 1.5K-FA", "Solid State", "Fully Automatic", "Standby"],
    str(screen_lines(HOME)))
check("nothing to note on the STANDBY screen", screen_message(HOME) == "",
      repr(screen_message(HOME)))
check("nothing to note on the OPERATE screen", screen_message(OPER) == "",
      repr(screen_message(OPER)))
CAT_ERROR = with_rows(HOME, {1: "", 2: "               CAT ERROR", 3: ""})
check("CAT ERROR named", screen_message(CAT_ERROR) == "CAT ERROR",
      repr(screen_message(CAT_ERROR)))
check("menu text kept (no home table to drop)",
      screen_message(MENU) == "SETUP MANUAL TUNE", repr(screen_message(MENU)))

# --- STATUS decoding gaps (SPE-dash) ----------------------------------------
LINE = ",15K,S,R,A,1,03,1a,0r,L,0000, 0.00, 0.00,38.5, 0.0, 28,000,000,{w},{a},"
st = parse_status(LINE.format(w="N", a="N"))
check("no warning, no alarm", st and st.warnings == "" and st.error == "")
st = parse_status(LINE.format(w="R", a="S"))
check("known letters", st and st.warnings == "POWER SWITCH HELD BY REMOTE"
      and st.error == "SWR EXCEEDING LIMITS", str(st and (st.warnings, st.error)))
st = parse_status(LINE.format(w="Q", a="Z"))
check("unknown letters shown, not blanked",
      st and st.warnings == "WARNING Q" and st.error == "ALARM Z",
      str(st and (st.warnings, st.error)))
st = parse_status(LINE.format(w="2", a="N"))
check("warning 2 = SO2R", st and st.warnings == "SO2R ANTENNA SELECTION ERROR")
st = parse_status(LINE.replace("15K", "15T").format(w="N", a="N"))
check("15T (1.5K-FA Taurus) model ID", st and st.model_id == "15T",
      str(st and st.model_id))
st = parse_status(LINE.replace(" 0.00, 0.00", " inf , inf ").format(w="N", a="N"))
check("SWR inf passed on as text", st and st.swr.strip() == "inf",
      str(st and st.swr))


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

# --- SerialHandler: auto unit, menu flag ------------------------------------
sent = []
h2 = SerialHandler(
    serial_config=SimpleNamespace(port="/dev/null", baudrate=115200,
                                  debug_raw_log=""),
    polling_config=SimpleNamespace(stall_reopen=15.0, tx_interval=0.2,
                                   idle_interval=1.0),
    on_state_update=sent.append,
    temperature_unit="auto",
)


def feed2(payload):
    h2._ingest_chunk(b"\xAA\xAA\xAA\x6A" + payload + b"\xAA\xAA\xAA\x6A")
    h2._buffer.clear()


check("auto starts at C", h2.temperature_unit == "C"
      and h2.temperature_unit_mode == "auto" and h2.state.temperature_unit_auto)
feed2(HOME_F)
check("auto follows the screen to F", h2.temperature_unit == "F",
      h2.temperature_unit)
check("no state sent before the first STATUS frame", sent == [], str(sent))
h2._last_csv_raw = b"x"           # a STATUS frame of this alive period
feed2(HOME)
check("auto back to C, state sent again", h2.temperature_unit == "C"
      and len(sent) == 1 and sent[-1].temperature_unit == "C")
check("set F fixes it", h2.set_temperature_unit("F") == "F"
      and h2.temperature_unit == "F" and not h2.state.temperature_unit_auto)
feed2(HOME)
check("fixed F ignores the screen", h2.temperature_unit == "F")
check("set auto takes the unit last seen", h2.set_temperature_unit("Auto") == "auto"
      and h2.temperature_unit == "C" and h2.state.temperature_unit_auto)
h3 = SerialHandler(
    serial_config=SimpleNamespace(port="/dev/null", baudrate=115200,
                                  debug_raw_log=""),
    polling_config=SimpleNamespace(stall_reopen=15.0, tx_interval=0.2,
                                   idle_interval=1.0),
    on_state_update=lambda s: None,
    temperature_unit="F",
)
check("config F stays fixed", h3.temperature_unit == "F"
      and h3.temperature_unit_mode == "F")

check("menu flag off at start", not h2.last_menu_open)
feed2(MENU)
check("menu flag on for a menu page", h2.last_menu_open)
feed2(OPER)
check("menu flag off on the OPERATE screen", not h2.last_menu_open)
check("TUNE LED off on the OPERATE screen", not h2.last_tune_active)

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
