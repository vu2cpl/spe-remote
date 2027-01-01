"""SPE Expert amplifier serial protocol parser and command builder."""

from __future__ import annotations  # Allow PEP 604 unions (X | None) on Python 3.9

import json
import logging
import re
from dataclasses import dataclass, asdict
from typing import Optional

logger = logging.getLogger(__name__)

# Command bytes for SPE Expert 1.3K-FA / 1.5K-FA / 2K-FA
# Packet format: 0x55 0x55 0x55 [CNT] [DATA...] [CHK]
# For single-byte commands: CNT=0x01, CHK=DATA
# Reference: SPE Application Programmer's Guide Rev 1.1

CMD_INPUT = b"\x55\x55\x55\x01\x01\x01"       # Toggle input port
CMD_BAND_DN = b"\x55\x55\x55\x01\x02\x02"     # Band down
CMD_BAND_UP = b"\x55\x55\x55\x01\x03\x03"     # Band up
CMD_ANTENNA = b"\x55\x55\x55\x01\x04\x04"     # Cycle TX antenna
CMD_L_MINUS = b"\x55\x55\x55\x01\x05\x05"     # ATU L minus
CMD_L_PLUS = b"\x55\x55\x55\x01\x06\x06"      # ATU L plus
CMD_C_MINUS = b"\x55\x55\x55\x01\x07\x07"     # ATU C minus
CMD_C_PLUS = b"\x55\x55\x55\x01\x08\x08"      # ATU C plus
CMD_TUNE = b"\x55\x55\x55\x01\x09\x09"        # Start ATU tuning
CMD_SWITCH_OFF = b"\x55\x55\x55\x01\x0A\x0A"  # Power OFF amplifier
CMD_POWER = b"\x55\x55\x55\x01\x0B\x0B"       # Toggle power level (L/M/H)
CMD_DISPLAY = b"\x55\x55\x55\x01\x0C\x0C"     # Display toggle
CMD_OPERATE = b"\x55\x55\x55\x01\x0D\x0D"     # Toggle operate/standby
CMD_CAT = b"\x55\x55\x55\x01\x0E\x0E"         # CAT mode
CMD_LEFT = b"\x55\x55\x55\x01\x0F\x0F"        # Left arrow / menu nav
CMD_RIGHT = b"\x55\x55\x55\x01\x10\x10"       # Right arrow / menu nav
CMD_SET = b"\x55\x55\x55\x01\x11\x11"         # Set / menu enter
CMD_BL_ON = b"\x55\x55\x55\x01\x82\x82"       # Backlight on
CMD_BL_OFF = b"\x55\x55\x55\x01\x83\x83"      # Backlight off
CMD_REQUEST = b"\x55\x55\x55\x01\x90\x90"     # Request status string
CMD_RCU_ON = b"\x55\x55\x55\x01\x80\x80"      # RCU (live LCD mirror) on
CMD_RCU_OFF = b"\x55\x55\x55\x01\x81\x81"     # RCU off

# Response packet type markers (byte immediately after AA AA AA sync)
RESP_STATUS_CNT = 0x43     # CSV status frame (67 bytes of data)
RESP_RCU_TYPE = 0x6A       # Proprietary LCD display frame in RCU mode

# Commands accessible via WebSocket. Names here MUST match the
# `wsCommandName` values in MacExpert's SPEProtocol.swift so both clients
# can drive the amp identically.
COMMANDS = {
    "input": CMD_INPUT,
    "band_dn": CMD_BAND_DN,
    "band_up": CMD_BAND_UP,
    "antenna": CMD_ANTENNA,
    "l_minus": CMD_L_MINUS,
    "l_plus": CMD_L_PLUS,
    "c_minus": CMD_C_MINUS,
    "c_plus": CMD_C_PLUS,
    "tune": CMD_TUNE,
    "power_off": CMD_SWITCH_OFF,
    "power_level": CMD_POWER,
    "display": CMD_DISPLAY,
    "oper": CMD_OPERATE,
    "cat": CMD_CAT,
    "left": CMD_LEFT,
    "right": CMD_RIGHT,
    "set": CMD_SET,
    "rcu_on": CMD_RCU_ON,
    "rcu_off": CMD_RCU_OFF,
    "backlight_on": CMD_BL_ON,
    "backlight_off": CMD_BL_OFF,
    "gain": CMD_POWER,           # Alias kept for backward compatibility
}

BAND_MAP = {
    "00": "160m", "01": "80m", "02": "60m", "03": "40m",
    "04": "30m", "05": "20m", "06": "17m", "07": "15m",
    "08": "12m", "09": "10m", "10": "6m", "11": "4m",
}

WARNING_MAP = {
    "M": "ALARM AMPLIFIER",
    "A": "NO SELECTED ANTENNA",
    "S": "SWR ANTENNA",
    "B": "NO VALID BAND",
    "P": "POWER LIMIT EXCEEDED",
    "O": "OVERHEATING",
    "Y": "ATU NOT AVAILABLE",
    "W": "TUNING WITH NO POWER",
    "K": "ATU BYPASSED",
    "R": "POWER SWITCH HELD BY REMOTE",
    "T": "COMBINER OVERHEATING",
    "C": "COMBINER FAULT",
    # 1.3K-FA firmware 09_11_21_B_V3 (found by danweecc/SPE-dash).
    "2": "SO2R ANTENNA SELECTION ERROR",
    "N": "",
}

ERROR_MAP = {
    "S": "SWR EXCEEDING LIMITS",
    "A": "AMPLIFIER PROTECTION",
    "D": "INPUT OVERDRIVING",
    "H": "EXCESS OVERHEATING",
    "C": "COMBINER FAULT",
    "N": "",
}



def letter_text(table: dict, letter: str, word: str) -> str:
    """Text for a STATUS warning / alarm letter. An unknown letter is
    shown as ``WARNING x`` / ``ALARM x`` rather than blanked, so a code
    we don't know yet is still seen (SPE-dash does the same)."""
    letter = letter.strip()
    if not letter:
        return ""
    if letter in table:
        return table[letter]
    return f"{word} {letter}"


# Amp ID code pattern: 2 digits + a capital letter (13K, 15K, 20K, and 15T
# for the 1.5K-FA Taurus). The byte offsets
# in the CSV status frame have been observed to shift by ±1 between firmware
# revisions / framing variants, so we scan the first few fields rather than
# trusting a fixed index.
_MODEL_RE = re.compile(r"^\d{2}[A-Z]$")
# Whether we've logged a sample of the parsed CSV fields yet. Helps debug
# field-offset drift on new firmwares without spamming the log.
_logged_first_parse = False

# The table at the bottom of the amp's home screen, as the RCU display
# frame carries it: two 40-character rows, headings above values, e.g.
#   IN |BAND|ANT|BNK| CAT | OUT | SWR | TEMP
#    1 | 40m| 1 | A |FLEX | LOW |--.--| 29.C
_HOME_HEADINGS = re.compile(r"IN .BAND.ANT.BNK. CAT .", re.DOTALL)
_LCD_COLUMNS = 40
_LCD_ROWS = 8
# The screen text starts at payload byte 5 (frame byte 9): 8 rows of 40.
_LCD_TEXT_AT = 5
# Payload byte 4 (frame byte 8) holds active-low indicators.
_IND_TUNE_LED = 0x40     # clear: front-panel TUNE LED on
_IND_MENU = 0x20         # clear: a SET menu page is open (SPE-dash)
# The °C / °F glyph pair at the end of the home screen's value row:
# 0xAA (the degree glyph), then 'C' or 'F' minus 0x20 (SPE-dash found it
# at frame bytes 327-328; seen on a 1.5K-FA on 2027-01-01).
_DEGREE_GLYPH = 0xAA
_UNIT_CODES = {0x23: "C", 0x26: "F"}


def _lcd_text(payload: bytes) -> str:
    """The display bytes as text. Display characters are ASCII minus
    0x20; glyph codes come out as non-ASCII characters."""
    return "".join(chr((b + 0x20) & 0xFF) for b in payload)


def _home_value_row(payload: bytes) -> int | None:
    """Payload index where the home screen's value row starts (the row
    under ``IN |BAND|ANT|BNK| CAT |…``), or None when the screen shows
    anything else or the frame is cut short."""
    m = _HOME_HEADINGS.search(_lcd_text(payload))
    if m is None:
        return None
    start = m.start() + _LCD_COLUMNS
    if len(payload) < start + _LCD_COLUMNS:
        return None
    return start


def parse_home_screen(payload: bytes) -> tuple[str, str] | None:
    """``(input, CAT type)`` from an RCU display payload, e.g. ``("1",
    "FLEX")``: the amp's selected input and the CAT type set for it.
    None when the screen shows anything else (menus, another layout) or
    the frame is cut short."""
    start = _home_value_row(payload)
    if start is None:
        return None
    row = _lcd_text(payload[start:start + _LCD_COLUMNS])
    port, cat = row[0:3].strip(), row[17:22].strip()
    if not port.isdigit() or not cat.isascii() or not cat.isprintable():
        return None
    return port, cat


def home_screen_temp_unit(payload: bytes) -> str | None:
    """``"C"`` or ``"F"``: the unit the amp shows its temperature in, read
    from the end of the home screen's value row (``29°C``). None when the
    home screen isn't shown or its TEMP column isn't where a 1.3K / 1.5K
    puts it (another layout is left to the config setting)."""
    start = _home_value_row(payload)
    if start is None:
        return None
    heading = _lcd_text(payload[start - _LCD_COLUMNS:start])
    if heading[-4:] != "TEMP":
        return None
    glyph, code = payload[start + 38], payload[start + 39]
    if glyph != _DEGREE_GLYPH:
        return None
    return _UNIT_CODES.get(code)


def indicator_tune_led(payload: bytes) -> bool | None:
    """True when the front-panel TUNE LED is on (payload byte 4 bit 0x40
    clear). None for a frame too short to carry the byte."""
    if len(payload) <= 4:
        return None
    return (payload[4] & _IND_TUNE_LED) == 0


def menu_page_open(payload: bytes) -> bool:
    """True when a SET menu page is open on the amp: payload byte 4 bit
    0x20 clear (SPE-dash, captured on a 1.3K-FA: menu ``D8``, STANDBY
    ``F8``, OPERATE ``E8``; a 1.5K-FA showed the same ``D8`` / ``F8`` /
    ``E8`` on 2027-01-01) *and* the home screen is not shown. The second
    test guards against the bit meaning something else on a firmware
    nobody has checked: a screen with the home table is never a menu."""
    if len(payload) <= 4 or payload[4] & _IND_MENU:
        return False
    return _home_value_row(payload) is None


# Words on the normal screens that say nothing about an event: the
# STANDBY title and mode word, and the OPERATE screen's meter labels
# (``PA OUT``, ``I PA``) and readings (``0 W pep``, ``0.0 A``).
_SCREEN_FIXED = ("EXPERT", "Solid State", "Fully Automatic", "Standby",
                 "Operate", "PA OUT", "I PA")
_METER_READING = re.compile(r"^[\d.]+ (W|W pep|A)$")
_RUN_RE = re.compile(r"[ -~]{3,}")


def screen_lines(payload: bytes) -> list[str]:
    """The display's readable text, one string per row that has some:
    printable runs of 3 or more characters, spaces tidied, runs joined
    with `` / ``. The home table's two rows are left out (their values
    are in STATUS already)."""
    text = _lcd_text(payload[_LCD_TEXT_AT:_LCD_TEXT_AT
                             + _LCD_ROWS * _LCD_COLUMNS])
    home = _home_value_row(payload)
    skip_from = (home - _LCD_TEXT_AT - _LCD_COLUMNS) if home is not None else None
    lines = []
    for r in range(_LCD_ROWS):
        at = r * _LCD_COLUMNS
        if skip_from is not None and at >= skip_from:
            break
        runs = [" ".join(run.split()) for run in _RUN_RE.findall(
            text[at:at + _LCD_COLUMNS])]
        runs = [run for run in runs if len(run) >= 3]
        if runs:
            lines.append(" / ".join(runs))
    return lines


def screen_message(payload: bytes) -> str:
    """What the screen says beyond its fixed layout, e.g. ``CAT ERROR``:
    :func:`screen_lines` less the title (``EXPERT 1.5K-FA``, ``Solid
    State``, ``Fully Automatic``), the mode word and meter scales. Empty
    on a normal home screen."""
    keep = []
    for line in screen_lines(payload):
        for run in line.split(" / "):
            if run.startswith(_SCREEN_FIXED) or _METER_READING.match(run):
                continue
            if not any(c.isalpha() for c in run):
                continue            # meter scales: "0 125 250 375 500"
            keep.append(run)
    return " / ".join(keep)


@dataclass
class AmplifierState:
    # MacExpert decodes this as JSON key "model_id" — keep the Python
    # field name aligned so dataclass-asdict serialisation matches the
    # client's CodingKey. (The legacy MacExpert v2.0.x release looks
    # for "model_id"; using just "model" here would silently leave the
    # client unable to detect the amp model and fall back to .unknown.)
    model_id: str = ""           # Amp ID code: "13K", "15K", "20K", or ""
    op_status: str = "Stby"
    tx_status: str = "RX"
    input: str = "0"
    band: str = "---"
    tx_antenna: str = "0"
    p_level: str = "0"
    p_out: str = "0"
    # Exponentially-smoothed version of p_out, in watts (float, not the raw
    # amp string). Added alongside p_out rather than replacing it so every
    # existing consumer (web/app.js, Node-RED's WS state -> Dashboard
    # payload, MacExpert) keeps seeing the raw instantaneous reading
    # unless it explicitly switches to this field. See
    # SerialHandler._consume_csv_frame for how it's computed.
    p_out_avg: float = 0.0
    # Peak-hold version of p_out, in watts. Tracks the single highest
    # sample seen in roughly the last _pout_peak_hold_s, then decays back
    # toward the live reading at a constant W/s once that window elapses
    # (a transceiver-style "PEP hold" meter, not a sample-and-decay
    # flicker).
    #
    # Important accuracy note: this is a SAMPLED approximation, not true
    # envelope-peak detection. The amp is polled at 25 Hz during TX
    # (tx_interval in config.yaml) — a 40ms gap between samples — so any
    # true RF envelope peak narrower than that gap can be missed entirely.
    # This will catch sustained voice/CW peaks a human operator cares
    # about; it will NOT match what a fast analog peak-reading wattmeter
    # or the amp's own internal ADC (if any) would show for short spikes.
    # See SerialHandler._consume_csv_frame for the hold/decay logic.
    p_out_peak: float = 0.0
    swr: str = "0"
    aswr: str = "0"
    voltage: str = "0"
    drain: str = "0"
    pa_temp: str = "0"           # Heatsink (upper on 2K-FA)
    pa_temp_lower: str = "0"     # Lower heatsink (2K-FA only; "000" on 1.3K-FA)
    pa_temp_combiner: str = "0"  # Combiner (2K-FA only)
    # Unit the amp is configured to report temps in. The protocol does not
    # carry this — it has to be set in config.yaml to match the amp's setup
    # menu. The server stamps it onto every state so clients can render
    # the right symbol and scale gauges. "C" or "F".
    temperature_unit: str = "C"
    # True while temperature_unit follows the amp's own display (config
    # amp.temperature_unit: auto, the default); False when the config or
    # the web toggle has fixed it to C or F.
    temperature_unit_auto: bool = False
    warnings: str = ""
    error: str = ""
    # The latest alarm or trip, kept until a newer one replaces it, so a
    # client can still show an alarm that was in STATUS for only a moment
    # (see spe/trip_watch.py). None until one has happened since start:
    #   {"at": epoch s, "kind": "alarm" | "trip", "alarm": text or "",
    #    "warnings": [texts], "message": screen text such as "CAT ERROR",
    #    "screen": [display lines]}
    alarm_event: Optional[dict] = None
    # Front-panel TUNE LED state, decoded from byte 4 bit 6 of the
    # most recent RCU LCD frame (see serial_handler.last_tune_active).
    # Stamped onto every state broadcast so all WS clients see when
    # the amp is in TUNE mode. CSV-only sources (no RCU running) leave
    # this False — the bit lives in the RCU stream, not CSV.
    tune_active: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @property
    def is_active(self) -> bool:
        # Only the actual TX state should accelerate polling. Treating
        # OPER (idle but armed) as "active" pushes the poll rate to
        # 5 Hz, which combined with the RCU heartbeat saturates the
        # amp's serial input buffer and causes user commands (OPER,
        # STBY, etc.) to be silently dropped.
        return self.tx_status == "TX"


def parse_status(line: str) -> AmplifierState | None:
    """Parse a comma-separated status line from the SPE amplifier.

    Expected format: 22 comma-separated fields, last field is \\r\\n.
    """
    data = line.strip().split(",")

    if len(data) < 21:
        logger.debug(f"Short status line ({len(data)} fields), skipping")
        return None

    try:
        # Validate the op-mode and TX-state fields strictly. The original
        # code mapped data[2]=="O"→Oper and "any other value"→Stby (same
        # for data[3]=="T"→TX, else RX). At aggressive poll rates a torn
        # / partially-overlapping CSV frame can land an unexpected byte
        # here — e.g. a shifted field or a stray whitespace — and the
        # lenient fallback silently flips op_status to "Stby" in the
        # middle of OPER+TX, producing a visible STANDBY-banner flicker
        # on the MacExpert client. Treat anything outside the known
        # alphabet as a corrupted frame and drop it; the next clean
        # poll will recover. Logged at WARNING so the trigger is
        # diagnosable without DEBUG.
        raw_op = data[2].strip()
        raw_tx = data[3].strip()
        if raw_op not in ("O", "S") or raw_tx not in ("T", "R"):
            logger.warning(
                f"Dropping CSV frame with unexpected op/tx fields: "
                f"data[2]={data[2]!r} data[3]={data[3]!r} "
                f"len={len(data)}"
            )
            return None
        op_status = "Oper" if raw_op == "O" else "Stby"
        tx_status = "TX" if raw_tx == "T" else "RX"

        # Extra temps only meaningful on 2K-FA (1.3K-FA reports "000").
        # Indexed defensively in case a short / oddly-padded line slips through.
        pa_temp_lower = data[16].strip() if len(data) > 16 else "0"
        pa_temp_combiner = data[17].strip() if len(data) > 17 else "0"

        # Scan the first few fields for an amp ID code (e.g. 13K / 15K / 20K).
        # Different firmware revisions place the ID at slightly different
        # offsets — this avoids hardcoding a single index that breaks on yours.
        model_id = ""
        for i in range(min(3, len(data))):
            cand = data[i].strip()
            if _MODEL_RE.match(cand):
                model_id = cand
                break

        # Log the parsed field layout exactly once so we can diagnose any
        # offset issue on a new firmware without enabling DEBUG logging.
        global _logged_first_parse
        if not _logged_first_parse:
            _logged_first_parse = True
            preview = [f"[{i}]={data[i]!r}" for i in range(min(8, len(data)))]
            logger.info(
                f"First CSV parse: model_id={model_id!r}, "
                f"len={len(data)}, fields: {' '.join(preview)}"
            )

        return AmplifierState(
            model_id=model_id,
            op_status=op_status,
            tx_status=tx_status,
            input=data[5],
            band=BAND_MAP.get(data[6], "???"),
            tx_antenna=data[7],
            p_level=data[9],
            p_out=data[10],
            swr=data[11],
            aswr=data[12],
            voltage=data[13],
            drain=data[14],
            pa_temp=data[15],
            pa_temp_lower=pa_temp_lower,
            pa_temp_combiner=pa_temp_combiner,
            warnings=letter_text(WARNING_MAP, data[18], "WARNING"),
            error=letter_text(ERROR_MAP, data[19], "ALARM"),
        )
    except (IndexError, KeyError) as e:
        logger.warning(f"Failed to parse status line: {e}")
        return None
