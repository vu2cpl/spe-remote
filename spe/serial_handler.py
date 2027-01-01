"""Async serial handler for SPE amplifier communication.

Uses plain pyserial (NOT serial_asyncio) on a background daemon thread for
reads. The thread pushes raw chunks into an asyncio queue via
``call_soon_threadsafe``; the asyncio event loop drains the queue and does
the framing. Writes go through a ``threading.Lock``-guarded wrapper so
coroutines never interleave packets on the wire.

Why not serial_asyncio: its internal ``_read_ready`` callback routinely
raises ``SerialException("readiness to read but returned no data")`` on
USB-serial adapters under moderate traffic, which bounces the port and
stalls RCU frame delivery. The blocking ``serial.Serial.read(...)`` call
used here never hits that code path, so the port stays up even under the
full RCU stream.

Parses two response types on the same byte stream:
  * CSV status frames (``AA AA AA`` + CNT=0x43 + 67 bytes + checksum +
    ``, CR LF`` on a live 1.5K-FA, 76 bytes in all; plain CRLF also taken)
  * RCU LCD display frames (``AA AA AA`` + type=0x6A + variable payload,
    terminated by the next sync or a quiet period)

CSV frames feed ``on_state_update``; RCU frames feed ``on_rcu_frame``.

Stalled reads (added 2026-11-15): a USB fault on the Pi (kernel log
``ftdi_sio ttyUSB0: usb_serial_generic_read_bulk_callback - urb stopped: -32``,
seen 2026-11-14 on both shack FTDI adapters) stops the driver's read URB for
good while the fd stays open and valid. Reads time out empty, writes still go
out, no exception reaches the reconnect path, and the amp reads "down" until
the service is restarted. Only a close + reopen restarts the URB, so
``_stall_watchdog`` reopens the port after ``polling.stall_reopen`` s with no
bytes. Silence also means "amp switched off", which the gateway cannot tell
apart, so the reopen backs off to ``_STALL_REOPEN_MAX`` while silence lasts.

The reopen must not move the DTR/RTS lines: DTR is the amp's remote power
line, and while it is held high the front-panel switch is overridden. A
plain close drops DTR (termios HUPCL), so ``_reopen_for_stall`` clears HUPCL
before closing, the next open re-applies the old DTR/RTS levels, and HUPCL
is set again so a service stop behaves as before. If HUPCL cannot be
cleared, the reopen is skipped and the watchdog turns itself off.

Stuck output (added 2026-12-06): a write only queues bytes in the kernel,
and the USB driver sends them. When RF stopped the FTDI's write URB
(``write_bulk_callback - urb stopped: -32``), the bytes never left, and
``port.flush()`` (pyserial's ``tcdrain``, which has no timeout) blocked the
event loop forever: WebSocket, HTTP and the TCP pass-through all froze until
a restart. Writes therefore never wait for the bytes to leave. Instead the
stall watchdog reopens the port, the same DTR-keeping way, when queued
bytes make no progress for ``_OUT_STUCK_AFTER`` s. That is also the case
``flush()`` was restored for in April 2026 ("writes accumulate and the
driver wedges"). The close of such a port runs in its own thread, because
the kernel waits up to ``closing_wait`` (30 s) for the bytes and usbserial
has no ``flush_buffer`` to discard them. The next open runs in an executor,
since it waits for that close.
"""

from __future__ import annotations  # Allow PEP 604 unions (X | None) on Python 3.9

import asyncio
import logging
import threading
import time
from typing import Callable, Optional

import serial
import serial.tools.list_ports

from spe.config import SerialConfig, PollingConfig
from spe.protocol import (
    CMD_REQUEST, CMD_RCU_ON, CMD_RCU_OFF, COMMANDS,
    RESP_STATUS_CNT, RESP_RCU_TYPE, parse_home_screen,
    AmplifierState, parse_status, home_screen_temp_unit, menu_page_open,
    indicator_tune_led,
)
from spe.trip_watch import CAPTURE_S, TripWatch

logger = logging.getLogger(__name__)

# RCU OFF->ON cycle cadence. The amp only emits one frame per
# RCU_ON request AND only when the display has changed since the
# last frame, so this interval is the worst-case latency for the
# app to discover front-panel events (TUNE LED toggle, cursor
# nav, screen switch). 0.5 s gives near-real-time tracking of
# the TUNE LED while staying clear of the amp's serial-buffer
# saturation envelope. Previously 1.5 s — bumped down 2026-06-19
# when MacExpert's TUNE LED indicator (driven by byte 4 bit 6 in
# the RCU frame) felt noticeably laggy against the front panel.
# If a regression appears (cursor flicker, freezes, dropped
# frames), back off to 1.0 s before going further.
_RCU_TICK_INTERVAL = 0.5  # seconds
_RCU_OFF_ON_GAP = 0.05    # seconds

# Force-flush an unterminated RCU frame if no new bytes arrive for this
# long. Covers static screens where the amp sends one frame and then goes
# silent until the next tick.
_RCU_QUIET_FLUSH = 0.3    # seconds

# Cap the receive buffer to prevent unbounded growth on a stuck parser.
_MAX_BUFFER = 4096

# What _consume_rcu_frame / _flush_open_rcu_frame strip off an RCU frame;
# raw listeners get it back so they see the bytes exactly as the amp sent.
_RCU_HEADER = b"\xAA\xAA\xAA" + bytes([RESP_RCU_TYPE])

# Blocking serial read timeout. Balances responsiveness against CPU churn
# in the reader thread. 100 ms is plenty — chunks arrive as fast as the
# amp sends them.
_READ_TIMEOUT = 0.1

# Stalled-read recovery (see module docstring).
_STALL_REOPEN_MAX = 60.0   # backoff cap while the amp stays silent
_POWER_HOLD = 6.0          # min reopen hold-off after a power click: the 1 s
                           # DTR sequence + the amp's 3-4.5 s boot, with margin
_WATCHDOG_TICK = 1.0       # seconds between stall checks
_RECONNECT_DELAY = 3.0     # after a real serial error (unchanged behaviour)

# Stuck-output recovery (see module docstring). A healthy FTDI sends a
# 6-byte packet in a few ms, so queued bytes that have not moved for 2 s
# mean the write side has stopped.
_OUT_STUCK_AFTER = 2.0     # seconds
_STOP_DRAIN = 0.5          # stop(): how long RCU_OFF may take to leave

# After a trip capture: the amp counts as still answering if a frame came
# this recently (RCU frames arrive every _RCU_TICK_INTERVAL).
_TRIP_ANSWERING = 1.5      # seconds


def _unit_mode(unit) -> str:
    """config / WebSocket value -> "auto", "C" or "F"."""
    u = str(unit).strip().upper()
    if u.startswith("A"):
        return "auto"
    return "F" if u.startswith("F") else "C"


def _close_quietly(port) -> None:
    try:
        port.close()
    except Exception:
        pass


def _in_daemon_thread(fn, *args) -> "asyncio.Future":
    """Run ``fn(*args)`` in a daemon thread; await its result on the loop.

    Not ``run_in_executor``: the default executor's threads are joined at
    interpreter exit, so an open still waiting on a closing handle (up to
    closing_wait, 30 s) would hold up the service's exit. If the awaiting
    side is gone by the time ``fn`` returns (cancelled, or the loop
    closed), a returned port is closed instead of leaking."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def settle(result, exc):
        if fut.done():                       # the awaiting task was cancelled
            if exc is None and result is not None:
                _close_quietly(result)
            return
        if exc is not None:
            fut.set_exception(exc)
        else:
            fut.set_result(result)

    def run():
        result, exc = None, None
        try:
            result = fn(*args)
        except BaseException as e:           # handed to the awaiting side
            exc = e
        try:
            loop.call_soon_threadsafe(settle, result, exc)
        except RuntimeError:                 # loop closed: nobody to hand it to
            if exc is None and result is not None:
                _close_quietly(result)

    threading.Thread(target=run, name="spe-serial-open", daemon=True).start()
    return fut


def _on_loop(loop: asyncio.AbstractEventLoop) -> bool:
    """True iff the caller runs on ``loop``'s thread."""
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


def _set_hupcl(port, on: bool) -> None:
    """Set or clear termios HUPCL (drop DTR/RTS on last close) on an open port."""
    import termios   # POSIX only; on Windows this raises and the caller copes
    attrs = termios.tcgetattr(port.fd)
    if on:
        attrs[2] |= termios.HUPCL
    else:
        attrs[2] &= ~termios.HUPCL
    termios.tcsetattr(port.fd, termios.TCSANOW, attrs)


class SerialHandler:
    """Manages serial communication with the SPE amplifier.

    Threading model:
      * Asyncio loop owns: command queue, frame parsing, callbacks.
      * Daemon thread owns: blocking reads from the serial port.
      * The thread posts byte chunks to asyncio via ``call_soon_threadsafe``.
      * Writes are synchronous from asyncio (pyserial's Serial.write is
        fast) but guarded by ``self._write_lock`` (threading.Lock) so the
        reader thread never sees a half-written packet. They never wait
        for the bytes to leave: a stalled USB write would freeze the loop.
        The stall watchdog watches queued bytes for progress instead.
    """

    def __init__(
        self,
        serial_config: SerialConfig,
        polling_config: PollingConfig,
        on_state_update: Callable[[AmplifierState], None],
        on_rcu_frame: Optional[Callable[[bytes], None]] = None,
        temperature_unit: str = "C",
    ):
        self.serial_config = serial_config
        self.polling_config = polling_config
        self.on_state_update = on_state_update
        self.on_rcu_frame = on_rcu_frame
        # Stamped onto every parsed state so clients can render the right
        # unit symbol. STATUS doesn't carry it; the home screen does
        # (``29°C``). "auto" (the default) follows the screen, starting
        # from C until it has been seen; "C" / "F" fix it (config.yaml or
        # the web toggle), for a screen layout we can't read.
        self._temp_auto = _unit_mode(temperature_unit) == "auto"
        self.temperature_unit = ("C" if self._temp_auto
                                 else _unit_mode(temperature_unit))
        self._amp_temp_unit: Optional[str] = None   # last seen on the screen

        self._port: serial.Serial | None = None
        self._connected = False
        self._running = False
        self._state = AmplifierState(temperature_unit=self.temperature_unit,
                                     temperature_unit_auto=self._temp_auto)

        self._command_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._write_lock = threading.Lock()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._reader_thread: threading.Thread | None = None
        self._stop_reader = threading.Event()

        self._buffer = bytearray()
        self._last_byte_at: float = 0.0

        # Stalled-read recovery (see module docstring). Times are monotonic.
        self._stall_after = float(getattr(polling_config, "stall_reopen", 2.0))
        self._opened_at: float = 0.0
        self._stall_hold_until: float = 0.0   # no stall reopen before this
        # Set only by note_power_action and never reset by incoming bytes
        # (a glitch byte while DTR toggles must not cut the hold short).
        self._power_hold_until: float = 0.0
        self._out_pending = 0                 # out_waiting at the last check
        self._reopen_interval = self._stall_after
        self._in_stall = False                # silence episode (log levels)
        self._stall_reopen_pending = False    # reconnect now, not in 3 s
        self._preserve_lines: tuple | None = None   # (dtr, rts) for the next open
        self.stall_reopens = 0
        # Stuck-output recovery: bytes write() accepted on the current port,
        # and how many of them had left (written - out_waiting) when that
        # number last moved or the queue was last seen empty.
        self._bytes_written = 0
        self._out_sent = 0
        self._out_sent_at = 0.0
        # Own backoff, as reads may keep working while writes stay stuck
        # (bytes from the amp reset the silence backoff, not this one).
        self._out_stuck_after = _OUT_STUCK_AFTER
        # Optional raw-byte capture for protocol investigation. When
        # serial.debug_raw_log is set in config.yaml, every chunk the
        # reader receives is appended as "<monotonic> <hex>\n" before
        # framing is attempted, so we can see frame types the parser
        # drops (anything that isn't CSV CNT=0x43 or RCU type=0x6A).
        # Off by default — production should never run with it enabled.
        self._raw_log_file = None
        raw_path = getattr(serial_config, "debug_raw_log", "") or ""
        if raw_path:
            try:
                # Buffered text mode; flush after each write so a SIGTERM
                # mid-capture still keeps everything to that point.
                self._raw_log_file = open(raw_path, "a", buffering=1)
                self._raw_log_file.write(
                    f"# spe-remote raw capture begin {time.monotonic():.3f}\n"
                )
                logger.warning(
                    f"DEBUG RAW LOG ON: every received byte → {raw_path}. "
                    "Disable in production (file grows unbounded)."
                )
            except OSError as e:
                logger.error(f"Could not open debug_raw_log={raw_path!r}: {e}")
                self._raw_log_file = None
        # Monotonic timestamp of the most recently parsed CSV state frame.
        # 0.0 means "no frame yet seen this session." Used to detect the
        # amp going dark even though the FTDI port is still open (e.g.
        # amp powered off while the USB-serial cable stays connected to
        # the Pi). Exposed via ``last_state_age``.
        self._last_state_at: float = 0.0
        # Same idea for RCU display frames. STANDBY emits CSV slower than
        # the alive-threshold, so without an RCU liveness signal the
        # presence heartbeat would flip to serial:"down" even though the
        # amp is fine. Exposed via ``last_rcu_age``.
        self._last_rcu_at: float = 0.0
        # The amp input the FlexRadio is on, learned from the amp's own
        # home screen: whichever input it last showed with "CAT FLEX".
        # None until it has shown that.
        self.flex_input: Optional[str] = None
        # The last CSV frame that parsed cleanly, exactly as the amp sent it
        # (sync to LF: 76 bytes on a 1.5K-FA). The raw-TCP pass-through replays it
        # to its clients' status requests. Exposed via ``last_csv_frame``.
        self._last_csv_raw: bytes | None = None
        # Silence this long ends an alive period (see _note_amp_frame).
        self._alive_threshold = float(
            getattr(polling_config, "amp_alive_threshold", 3.0))
        # Called with each whole RCU frame (header included). Separate from
        # on_rcu_frame, which gets the payload only (the WebSocket contract).
        self._rcu_listeners: list = []
        # Last broadcast op_status — used to log transitions at WARNING
        # so unexpected Oper↔Stby flips during TX (typical RF-on-FTDI
        # corruption signature) show up in journald without DEBUG noise.
        # Diagnostic-only; no behaviour change.
        self._prev_op_status: str = ""

        # --- p_out averaging (EMA) -----------------------------------
        # Smoothing factor: higher = faster response / less smoothing.
        # 0.15 settles roughly over ~1s at the 25 Hz TX poll rate
        # (tx_interval=0.04s in config.yaml), which is in the same
        # ballpark as a typical "AVG" meter ballistic on a transceiver.
        # Tune by feel if it reads too twitchy or too sluggish.
        self._pout_avg_alpha: float = 0.15
        self._pout_avg: float | None = None
        # Tracks the (op_status, tx_status) pair the average was last
        # computed for. On any change — most importantly RX -> TX at the
        # start of a transmission — we reset rather than smooth, so the
        # first few samples of a new transmission aren't dragged down by
        # whatever idle/zero reading preceded it.
        self._pout_avg_key: tuple[str, str] | None = None

        # --- p_out peak-hold ------------------------------------------
        # How long the held peak stays pinned before it starts decaying
        # back toward the live reading. 2.5s matches the de-facto PEP
        # hold convention on most modern transceivers.
        self._pout_peak_hold_s: float = 2.5
        # Once the hold window expires, how fast the displayed peak falls
        # back toward the current reading, in watts per second. Purely
        # cosmetic (stops the number "snapping" downward, which reads as
        # jumpy in exactly the way this feature exists to avoid). A full
        # 1500W -> 0W fall takes ~2.5s. The fall is scaled by real elapsed
        # time between frames, so the rate is independent of the sample
        # rate (see _consume_csv_frame).
        self._pout_peak_decay_w_per_s: float = 600.0
        self._pout_peak: float = 0.0
        # Monotonic timestamp the hold window is measured from (set when
        # _pout_peak was last pinned: a new high, or a reset transition).
        self._pout_peak_at: float = 0.0
        # Monotonic timestamp of the previous frame — the decay step
        # multiplies the W/s rate by (now - this) so the fall is a true
        # constant W/s regardless of how fast frames arrive.
        self._pout_peak_prev_tick: float = 0.0
        # Same reset-on-transition rule as the average — see
        # _pout_avg_key above for why.
        self._pout_peak_key: tuple[str, str] | None = None
        # TUNE LED state from the latest RCU frame's byte 4 bit 6.
        # False until at least one RCU frame has arrived; thereafter
        # mirrors the front-panel LED with at most _RCU_TICK_INTERVAL
        # latency. Used by the Phase-2 tune orchestrator and exposed
        # to WS clients as the ``tune_active`` field on each state
        # broadcast.
        self._last_tune_active: bool = False
        # A SET menu page is open on the amp (protocol.menu_page_open).
        # The sweep won't press TUNE and the OPERATE failsafe presses
        # DISPLAY only while this is True. False until a frame says so.
        self._last_menu_open: bool = False
        # Alarm latch + trip log (spe/trip_watch.py).
        self.trip_watch = TripWatch()

    @property
    def state(self) -> AmplifierState:
        return self._state

    @property
    def last_state_age(self) -> float:
        """Seconds since the last successful CSV state-frame parse.

        Returns ``float('inf')`` if no frame has been seen this session.
        Use this to detect "amp is off but port is still open" — the
        ``connected`` property only reflects USB-FTDI link state, which
        stays True even when the amp's CPU is dead.
        """
        if self._last_state_at == 0.0:
            return float("inf")
        return time.monotonic() - self._last_state_at

    @property
    def last_rcu_age(self) -> float:
        """Seconds since the most recent RCU display frame arrived.

        Returns ``float('inf')`` if no RCU frame has been seen this
        session. Pair with ``last_state_age`` for a true "amp on the
        wire" signal — STANDBY slows CSV below the heartbeat threshold
        but the RCU OFF→ON ticker keeps frames flowing every ~1.5 s.
        """
        if self._last_rcu_at == 0.0:
            return float("inf")
        return time.monotonic() - self._last_rcu_at

    def amp_alive(self, threshold: float) -> bool:
        """True iff the amp sent a CSV state frame or an RCU display frame
        within the last ``threshold`` seconds.

        The one definition of "the amp is replying", shared by the
        presence heartbeat (``serial: "up"|"down"``) and by the
        WebSocket's on-connect snapshot. ``connected`` cannot answer
        this: the FTDI port stays open while the amp is powered off.
        """
        return min(self.last_state_age, self.last_rcu_age) < threshold

    @property
    def last_csv_frame(self) -> Optional[bytes]:
        """The most recent CSV status frame that parsed cleanly, byte for byte
        as the amp sent it (``AA AA AA 43`` … ``2C 0D 0A``, 76 bytes on a
        1.5K-FA). ``None`` until the first one, and again once the amp has
        been silent (no CSV or RCU frame) for ``amp_alive_threshold`` s: a
        frame from before a power cycle is never served after it. Within an
        alive period, pair it with :meth:`amp_alive`."""
        return self._last_csv_raw

    def add_rcu_listener(self, callback: Callable[[bytes], None]) -> None:
        """Call ``callback`` with every RCU frame the amp emits, whole:
        ``AA AA AA 6A`` + payload, exactly as received. Runs on the asyncio
        loop; an exception in one listener is logged and does not stop the
        others or ``on_rcu_frame``."""
        self._rcu_listeners.append(callback)

    @property
    def last_tune_active(self) -> bool:
        """True iff the most recent RCU frame had byte 4 bit 6 CLEAR,
        meaning the front-panel TUNE LED is on. Stays False until at
        least one frame has arrived; thereafter mirrors the LED with
        at most ``_RCU_TICK_INTERVAL`` (currently 0.5 s) latency.

        Read by the Phase-2 tune orchestrator to gate the Flex carrier
        transitions (carrier comes on after we confirm True; we wait
        for False before stepping to the next sweep frequency).
        """
        return self._last_tune_active

    @property
    def last_menu_open(self) -> bool:
        """True iff the most recent RCU frame showed a SET menu page
        (``protocol.menu_page_open``). Pair with ``last_rcu_age``: it
        keeps its last value while no frames arrive."""
        return self._last_menu_open

    @property
    def temperature_unit_mode(self) -> str:
        """"auto", "C" or "F": the setting, not the unit in use."""
        return "auto" if self._temp_auto else self.temperature_unit

    @property
    def connected(self) -> bool:
        return self._connected

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        self._running = True
        self._loop = asyncio.get_running_loop()
        while self._running:
            try:
                if not await self._open_port():
                    continue            # stop() came during the open
                await self._run_loop()
            except (serial.SerialException, OSError) as e:
                logger.error(f"Serial error: {e}")
            finally:
                self._teardown_port()
            if self._running:
                if self._stall_reopen_pending:
                    # Stall reopen: straight back in, so a power-ON click
                    # never lands in a gap with no port.
                    self._stall_reopen_pending = False
                    await asyncio.sleep(0.05)
                else:
                    logger.info(f"Reconnecting in {_RECONNECT_DELAY:.0f} seconds...")
                    await asyncio.sleep(_RECONNECT_DELAY)

    async def stop(self) -> None:
        self._running = False
        self._stop_reader.set()
        port = self._port
        if port and port.is_open:
            try:
                self._safe_write(CMD_RCU_OFF)
            except Exception:
                pass
            # Give RCU_OFF a moment to leave, without blocking the loop.
            await self._wait_drained(port, _STOP_DRAIN)
        self._teardown_port()

    @staticmethod
    async def _wait_drained(port, timeout: float) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if not port.is_open or port.out_waiting <= 0:
                    return
            except Exception:
                return
            await asyncio.sleep(0.01)

    def send_command(self, command: str) -> None:
        """Queue one command for the wire. Safe from any thread: an
        asyncio.Queue is not thread-safe, so a call from off the loop
        (``PowerController.power_off`` runs in an executor) is handed to
        the loop rather than touching the queue directly."""
        cmd_bytes = COMMANDS.get(command)
        if not cmd_bytes:
            logger.warning(f"Unknown command: {command}")
            return
        loop = self._loop
        if loop is not None and not loop.is_closed() and not _on_loop(loop):
            loop.call_soon_threadsafe(self._enqueue, command, cmd_bytes)
        else:
            self._enqueue(command, cmd_bytes)

    def _enqueue(self, command: str, cmd_bytes: bytes) -> None:
        """On the loop. While there is no port (a reconnect, or a stall
        reopen whose open waits up to closing_wait) a command is dropped and
        logged: clicks made during the outage must not all go out back to
        back when the port returns."""
        if self._port is None:
            logger.warning(f"Command dropped, serial port is down: {command}")
            return
        self._command_queue.put_nowait(cmd_bytes)
        self.trip_watch.note_command(command, time.monotonic())
        logger.info(f"Queued command: {command}")

    def set_temperature_unit(self, unit: str) -> str:
        """Set the temperature unit: "auto" (follow the amp's screen),
        "C" or "F" (fixed).

        Also patches the cached _state and re-fires the on_state_update
        callback, so connected clients flip immediately without having
        to wait for the next CSV poll. Returns the normalised setting
        ("auto", "C" or "F").
        """
        mode = _unit_mode(unit)
        auto = mode == "auto"
        unit = (self._amp_temp_unit or self.temperature_unit) if auto else mode
        if auto != self._temp_auto or unit != self.temperature_unit:
            self._temp_auto = auto
            self.temperature_unit = unit
            self._state.temperature_unit = unit
            self._state.temperature_unit_auto = auto
            self._rebroadcast("unit change")
            logger.info("Temperature unit set to %s%s", mode,
                        f" (the amp shows °{unit})" if auto and self._amp_temp_unit
                        else "")
        return mode

    def _rebroadcast(self, why: str) -> None:
        """Send the cached state again (a field changed between polls)."""
        try:
            self.on_state_update(self._state)
        except Exception as e:
            logger.warning(f"State callback during {why} failed: {e}")

    # ------------------------------------------------------------------
    # Port open / close
    # ------------------------------------------------------------------

    async def _open_port(self) -> bool:
        """Open the port and start its reader. False (with nothing left
        open) if ``stop()`` was called while the open waited."""
        log = logger.debug if self._in_stall else logger.info
        log(
            f"Connecting to {self.serial_config.port} "
            f"at {self.serial_config.baudrate} baud..."
        )
        lines, self._preserve_lines = self._preserve_lines, None
        # Off the event loop: if the previous handle is still closing (the
        # kernel waits for its unsent bytes, see _close_port), this open
        # waits for it, and the dashboard must keep running meanwhile.
        port = await _in_daemon_thread(self._make_port, lines)
        if not self._running:
            # stop() ran during the open and already sent RCU_OFF (or had no
            # port to send it on). Nothing may follow it on the wire.
            self._close_port(port)
            return False
        try:
            _set_hupcl(port, True)   # the default; undoes the stall path's clear
        except Exception as e:
            logger.debug(f"Could not set HUPCL: {e}")
        self._port = port
        self._connected = True
        # Anything still queued predates the outage (send_command drops
        # while there is no port; this catches a hand-off already in flight).
        dropped = 0
        while not self._command_queue.empty():
            self._command_queue.get_nowait()
            dropped += 1
        if dropped:
            logger.warning(
                f"Dropped {dropped} command(s) queued while the port was down")
        self._buffer.clear()
        self._last_byte_at = 0.0
        self._opened_at = time.monotonic()
        self._bytes_written = 0
        self._out_sent = 0
        self._out_sent_at = self._opened_at
        log("Serial connected")

        # Fire up the reader thread. Each thread gets its own stop event:
        # a shared one cleared here could let the previous thread (still
        # inside its last read) carry on and tear down this new port.
        self._stop_reader = threading.Event()
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(port, self._stop_reader),
            name="spe-serial-reader",
            daemon=True,
        )
        self._reader_thread.start()

        # Initial status request + enable RCU.
        self._safe_write(CMD_REQUEST)
        self._safe_write(CMD_RCU_ON)
        return True

    def _make_port(self, lines):
        """Open the serial port (blocking; run in an executor)."""
        if lines is None:
            return serial.Serial(
                port=self.serial_config.port,
                baudrate=self.serial_config.baudrate,
                timeout=_READ_TIMEOUT,
                write_timeout=1.0,
            )
        # Stall reopen: open with the DTR/RTS levels the old handle had,
        # so the amp's remote-power line does not move.
        port = serial.Serial(
            baudrate=self.serial_config.baudrate,
            timeout=_READ_TIMEOUT,
            write_timeout=1.0,
        )
        port.port = self.serial_config.port
        port.dtr, port.rts = lines
        port.open()
        return port

    @staticmethod
    def _close_port(port) -> None:
        """Close without blocking the event loop on bytes that can't leave.

        With bytes still queued the kernel's close waits up to closing_wait
        (30 s on usbserial) for them, and usbserial has no flush_buffer, so
        tcflush can't discard them first. Such a close runs in a daemon
        thread; a quiet port closes here as before."""
        try:
            if not port.is_open:
                return
            pending = port.out_waiting
        except Exception:
            pending = 0
        if pending:
            threading.Thread(target=_close_quietly, args=(port,),
                             name="spe-serial-close", daemon=True).start()
        else:
            _close_quietly(port)

    def _teardown_port(self) -> None:
        """Close the port and signal the reader thread to exit. Idempotent."""
        self._connected = False
        self._stop_reader.set()

        # Drop queued user commands so stale presses don't fire on a
        # different menu after the reconnect completes.
        try:
            while not self._command_queue.empty():
                self._command_queue.get_nowait()
        except Exception:
            pass

        port = self._port
        self._port = None
        if port is not None:
            self._close_port(port)

        # Don't join the reader thread here — we're potentially on the
        # same thread or need to avoid blocking the event loop. The
        # thread exits naturally once its serial handle is closed.

    # ------------------------------------------------------------------
    # Write path (asyncio side, but synchronous)
    # ------------------------------------------------------------------

    def _safe_write(self, payload: bytes) -> None:
        port = self._port
        if port is None or not port.is_open:
            logger.warning(
                f"Serial write skipped: port {'None' if port is None else 'closed'} "
                f"(payload={payload.hex()})"
            )
            return
        # Back-pressure: if the OS-level write buffer is already piling
        # up (FTDI hasn't drained yet), drop low-priority RCU heartbeat
        # writes rather than queueing more. RCU_OFF/RCU_ON are 0x80/0x81
        # — losing one tick is harmless; the next tick will produce a
        # frame. Dropping a user command (any other code) would lose a
        # button press, so we always commit those.
        is_rcu_tick = payload in (CMD_RCU_OFF, CMD_RCU_ON, CMD_REQUEST)
        try:
            waiting = port.out_waiting
        except Exception:
            waiting = 0
        if is_rcu_tick and waiting > 64:
            logger.debug(
                f"Backpressure: skipping {payload.hex()} "
                f"(out_waiting={waiting})"
            )
            return
        with self._write_lock:
            try:
                logger.debug(f"Serial write: {payload.hex()}")
                n = port.write(payload)
                # No flush(): it is tcdrain, with no timeout, and a stalled
                # USB write (RF, 2026-12-06) blocked it, and with it the
                # whole event loop, forever. Bytes that pile up instead are
                # caught by _output_stuck and recovered by a reopen.
                self._bytes_written += n if isinstance(n, int) else len(payload)
            except (serial.SerialException, OSError) as e:
                logger.warning(f"Serial write failed: {e}")

    # ------------------------------------------------------------------
    # Reader thread
    # ------------------------------------------------------------------

    def _reader_loop(self, port, stop: threading.Event) -> None:
        loop = self._loop
        if port is None or loop is None:
            return
        spurious_count = 0
        while not stop.is_set():
            try:
                data = port.read(256)
            except serial.SerialException as e:
                if stop.is_set():
                    return      # port closed under us on purpose
                msg = str(e)
                if "readiness to read but returned no data" in msg:
                    # Linux USB-serial kernel-level spurious readable flag.
                    # The port is actually fine — just the poll() flag is
                    # lying. Retry rather than tear down the connection.
                    spurious_count += 1
                    if spurious_count % 100 == 1:
                        logger.debug(
                            f"Suppressed spurious USB-serial poll glitch "
                            f"(count={spurious_count})"
                        )
                    # Tiny sleep so we don't spin at 100% CPU if the glitch
                    # is rapid-fire.
                    time.sleep(0.005)
                    continue
                logger.error(f"Serial read failed: {e}")
                loop.call_soon_threadsafe(self._signal_disconnect, port)
                return
            except (OSError, TypeError, ValueError) as e:
                # TypeError/ValueError: pyserial reading an fd that was just
                # closed by teardown.
                if stop.is_set():
                    return
                logger.error(f"Serial read OS error: {e}")
                loop.call_soon_threadsafe(self._signal_disconnect, port)
                return
            if not data:
                # Timeout with no data — not an error, just continue.
                continue
            if stop.is_set():
                # Told to stop during the read. A stuck port may still be
                # closing in the background while the new one is open, so
                # its last chunk must not reach the shared buffer.
                return
            spurious_count = 0  # Real data flushes the glitch state.
            loop.call_soon_threadsafe(self._ingest_chunk, bytes(data))

    def _signal_disconnect(self, port) -> None:
        """Called on the asyncio loop when a reader thread has bailed.
        Tearing down the port here causes ``_run_loop`` to exit which kicks
        off a reconnect from ``start``'s outer loop. Ignored when that
        reader's port is no longer the current one (already replaced)."""
        if port is not self._port:
            return
        # Full teardown, not just a close: with bytes queued the close runs
        # in the background, and pyserial keeps is_open=True and the old fd
        # number until it returns (up to closing_wait), while the kernel
        # frees that number at once. self._port must not point at it: the
        # connection watchdog would never see it closed, writes would go to
        # a dead (or reused) fd, and a stall reopen's _set_hupcl would fail
        # and switch stall recovery off. _connection_watchdog sees None and
        # ends the run loop, and start() reconnects.
        self._teardown_port()

    def _ingest_chunk(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._raw_log_file is not None:
            # One line per chunk, monotonic seconds (5 dp = 10 µs) so we
            # can align with parse-side events later. Hex with no spaces
            # for compactness — analysis tools can split on byte width.
            try:
                self._raw_log_file.write(
                    f"{time.monotonic():.5f} {chunk.hex()}\n"
                )
            except OSError as e:
                logger.error(f"raw log write failed (disabling): {e}")
                try:
                    self._raw_log_file.close()
                except Exception:
                    pass
                self._raw_log_file = None
        self._buffer.extend(chunk)
        self._last_byte_at = time.monotonic()
        if self._in_stall:
            self._in_stall = False
            logger.info("Amp replying again")
        self._reopen_interval = self._stall_after
        self._stall_hold_until = 0.0
        if len(self._buffer) > _MAX_BUFFER:
            logger.warning("Receive buffer overflowed, dropping stale bytes")
            self._buffer.clear()
            return
        self._drain_buffer()

    # ------------------------------------------------------------------
    # Asyncio background loops
    # ------------------------------------------------------------------

    async def _run_loop(self) -> None:
        poll_task = asyncio.create_task(self._poll_loop())
        cmd_task = asyncio.create_task(self._command_loop())
        rcu_task = asyncio.create_task(self._rcu_tick_loop())
        flush_task = asyncio.create_task(self._quiet_flush_loop())
        watchdog_task = asyncio.create_task(self._connection_watchdog())
        stall_task = asyncio.create_task(self._stall_watchdog())

        tasks = [poll_task, cmd_task, rcu_task, flush_task, watchdog_task,
                 stall_task]
        try:
            done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, asyncio.CancelledError):
                    raise exc
        finally:
            for task in tasks:
                task.cancel()
            # Await cancellations so they don't log "was never retrieved".
            for task in tasks:
                try:
                    await task
                except BaseException:
                    pass

    async def _connection_watchdog(self) -> None:
        """Returns (exits the _run_loop) once the port has been torn down
        by a reader-thread error. Keeps the outer reconnect logic simple."""
        while self._running:
            if self._port is None or not self._port.is_open:
                return
            await asyncio.sleep(0.25)

    async def _stall_watchdog(self) -> None:
        """Returns (ending ``_run_loop``, so ``start`` reconnects at once)
        after closing a port that has been silent for ``stall_reopen`` s, or
        whose queued output has not moved for ``_out_stuck_after`` s.
        ``stall_reopen: 0`` turns both off."""
        while self._running:
            await asyncio.sleep(_WATCHDOG_TICK)
            now = time.monotonic()
            stuck = self._output_stuck(now)    # every tick: tracks progress
            if (stuck and self._stall_after > 0
                    and now >= self._stall_hold_until
                    and now >= self._power_hold_until):
                if self._reopen_for_stall(stuck):
                    self._out_stuck_after = min(self._out_stuck_after * 2,
                                                _STALL_REOPEN_MAX)
                    return
                continue
            if self._out_pending > 0:
                # An SPE replies only when polled, so writes that don't leave
                # also mean silence. That is the stuck-output path's case
                # (logged and backed off as such), not a read stall.
                continue
            if self._stall_due(now) and self._reopen_for_stall():
                return

    def _output_stuck(self, now: float) -> Optional[str]:
        """A reason to reopen when bytes queued for the amp have not moved
        for _OUT_STUCK_AFTER s, else None. Progress is bytes written minus
        bytes still queued, so a healthy port that is busy never counts."""
        self._out_pending = 0
        port = self._port
        if port is None or not port.is_open:
            return None
        try:
            waiting = int(port.out_waiting)
        except Exception:
            return None
        self._out_pending = waiting
        sent = self._bytes_written - waiting
        if waiting <= 0 or sent != self._out_sent:
            if sent > self._out_sent:
                self._out_stuck_after = _OUT_STUCK_AFTER   # writes flow again
            self._out_sent, self._out_sent_at = sent, now
            return None
        stuck_for = now - self._out_sent_at
        if stuck_for < self._out_stuck_after:
            return None
        return (f"Serial output stuck: {waiting} bytes to the amp unsent for "
                f"{stuck_for:.0f} s (USB write stalled)")

    def _stall_due(self, now: float) -> bool:
        if self._stall_after <= 0:
            return False
        port = self._port
        if (port is None or not port.is_open or now < self._stall_hold_until
                or now < self._power_hold_until):
            return False
        return now - max(self._last_byte_at, self._opened_at) >= self._stall_after

    def _reopen_for_stall(self, stuck: Optional[str] = None) -> bool:
        """Close the silent (or, with ``stuck``, the stuck-output) port
        without moving DTR/RTS; the next ``_open_port`` re-applies the
        saved levels. False = skipped."""
        port = self._port
        now = time.monotonic()
        try:
            lines = (bool(port.dtr), bool(port.rts))
            _set_hupcl(port, False)
        except Exception as e:
            what = ("output stuck" if stuck
                    else f"silent for {self._stall_after:.0f} s")
            logger.error(
                f"Serial {what} but the port can't be reopened without "
                f"dropping DTR ({e}); stall recovery off for this run. If the "
                f"amp stays 'down', restart spe-remote."
            )
            self._stall_after = 0
            return False
        if stuck:
            logger.warning(
                f"{stuck}; reopening the serial port (DTR={int(lines[0])} "
                f"RTS={int(lines[1])} kept)."
            )
        elif not self._in_stall:
            self._in_stall = True
            since = (f"{now - self._last_byte_at:.0f} s" if self._last_byte_at
                     else "since the port opened")
            logger.warning(
                f"No bytes from the amp ({since}); reopening the serial port in "
                f"case the USB read stalled (DTR={int(lines[0])} RTS={int(lines[1])} "
                f"kept). Retrying with backoff up to {_STALL_REOPEN_MAX:.0f} s "
                f"while it stays silent (normal when the amp is off)."
            )
        else:
            logger.debug("Amp still silent; reopening the serial port again")
        self.stall_reopens += 1
        self._preserve_lines = lines
        self._stall_reopen_pending = True
        self._stall_hold_until = now + self._reopen_interval
        self._reopen_interval = min(self._reopen_interval * 2, _STALL_REOPEN_MAX)
        self._stop_reader.set()
        try:
            port.cancel_read()      # wake the reader out of its blocking read
        except Exception:
            pass
        return True

    def note_power_action(self) -> None:
        """Called by PowerController before a power ON/OFF: a click means the
        amp is wanted now, so drop the backoff, but hold stall reopens off for
        one stall period, and at least ``_POWER_HOLD``, so the DTR sequence
        and the amp's 3-4.5 s boot are never cut short by a reopen. (The
        sequence holds the port for 1 s: a reopen inside it would put the
        final DTR=1 on the closed handle.)"""
        self._reopen_interval = self._stall_after
        self._power_hold_until = time.monotonic() + max(self._stall_after,
                                                        _POWER_HOLD)

    async def _poll_loop(self) -> None:
        while self._running:
            interval = (
                self.polling_config.tx_interval
                if self._state.is_active
                else self.polling_config.idle_interval
            )
            await asyncio.sleep(interval)
            # stop() awaits RCU_OFF leaving; nothing may follow it.
            if not self._running:
                return
            if self._command_queue.empty():
                self._safe_write(CMD_REQUEST)

    async def _command_loop(self) -> None:
        while self._running:
            cmd = await self._command_queue.get()
            if not self._running:
                return
            self._safe_write(cmd)

    async def _rcu_tick_loop(self) -> None:
        while self._running:
            await asyncio.sleep(_RCU_TICK_INTERVAL)
            if not self._running:
                return
            self._safe_write(CMD_RCU_OFF)
            await asyncio.sleep(_RCU_OFF_ON_GAP)
            if not self._running:
                return
            self._safe_write(CMD_RCU_ON)

    async def _quiet_flush_loop(self) -> None:
        while self._running:
            await asyncio.sleep(_RCU_QUIET_FLUSH / 2)
            if not self._buffer:
                continue
            if self._last_byte_at == 0.0:
                continue
            if time.monotonic() - self._last_byte_at < _RCU_QUIET_FLUSH:
                continue
            self._flush_open_rcu_frame()

    # ------------------------------------------------------------------
    # Frame extraction (same as the serial_asyncio version)
    # ------------------------------------------------------------------

    def _drain_buffer(self) -> None:
        while True:
            sync = self._find_sync(0)
            if sync is None:
                if len(self._buffer) > 3:
                    del self._buffer[:-3]
                return
            if sync > 0:
                del self._buffer[:sync]
            if len(self._buffer) < 4:
                return

            marker = self._buffer[3]
            if marker == RESP_STATUS_CNT:
                if not self._consume_csv_frame():
                    return
            elif marker == RESP_RCU_TYPE:
                if not self._consume_rcu_frame():
                    return
            else:
                del self._buffer[:1]

    def _find_sync(self, start: int) -> int | None:
        buf = self._buffer
        end = len(buf) - 2
        i = start
        while i < end:
            if buf[i] == 0xAA and buf[i + 1] == 0xAA and buf[i + 2] == 0xAA:
                return i
            i += 1
        return None

    def _consume_csv_frame(self) -> bool:
        """CSV: 3 sync + 1 CNT + 67 data + 2 checksum, then the terminator.

        The terminator seen on a live 1.5K-FA (2026-12-06) is ``, CR LF``
        (2C 0D 0A), so that frame is 76 bytes; a plain ``CR LF`` makes it
        75. Both are taken whole, because ``last_csv_frame`` must be the
        exact bytes the amp sent. The LF is only taken if it is one, so a
        frame that ends early can't swallow the next frame's sync.
        """
        length = self._buffer[3]
        total = 3 + 1 + length + 2 + 2
        if len(self._buffer) < total:
            return False
        if self._buffer[total - 2:total] == b",\r":
            if len(self._buffer) == total:
                return False            # wait for the LF
            if self._buffer[total] == 0x0A:
                total += 1
        raw = bytes(self._buffer[:total])
        payload = raw[4:4 + length]
        del self._buffer[:total]
        try:
            line = payload.decode("ascii", errors="replace")
            state = parse_status(line)
            if state:
                # Stamp the configured temperature unit onto every state.
                # The protocol doesn't tell us C vs F, so without this the
                # web client would have to assume one.
                state.temperature_unit = self.temperature_unit
                state.temperature_unit_auto = self._temp_auto
                state.tune_active = self._last_tune_active
                # Diagnostic: log every op_status transition with the raw
                # decoded line + parsed (op,tx). Helps tell apart:
                #   - amp legitimately blipping to Stby (firmware quirk
                #     during band/ant switch / ATU tune / cmd ack);
                #   - RF-corrupted FTDI bytes producing fake Stby during
                #     high-power TX (the leading suspect for "continuous
                #     STANDBY flash during TX");
                #   - Node-RED or another WS client toggling oper/stby.
                # WARNING level so it surfaces in journald without DEBUG.
                if state.op_status != self._prev_op_status:
                    logger.warning(
                        f"op_status transition: "
                        f"{self._prev_op_status or '(init)'} -> {state.op_status} "
                        f"(tx={state.tx_status}) raw={line!r}"
                    )
                    self._prev_op_status = state.op_status

                # p_out averaging. Reset (don't smooth) across an op/tx
                # transition — e.g. RX -> TX at the start of a transmission
                # — so the average doesn't start a new TX dragged down by
                # whatever was reading during idle/standby.
                pout_key = (state.op_status, state.tx_status)
                try:
                    pout_raw = float(state.p_out)
                except (TypeError, ValueError):
                    pout_raw = 0.0
                if self._pout_avg is None or pout_key != self._pout_avg_key:
                    self._pout_avg = pout_raw
                else:
                    a = self._pout_avg_alpha
                    self._pout_avg = a * pout_raw + (1 - a) * self._pout_avg
                self._pout_avg_key = pout_key
                state.p_out_avg = round(self._pout_avg, 1)

                # p_out peak-hold. Reset on the same op/tx transitions as
                # the average, for the same reason — a fresh TX shouldn't
                # start by holding whatever the amp last read during idle.
                now = time.monotonic()
                if pout_key != self._pout_peak_key:
                    # New TX/RX context — start the hold fresh at the live
                    # reading.
                    self._pout_peak = pout_raw
                    self._pout_peak_at = now
                elif pout_raw >= self._pout_peak:
                    # New high sample — pin it and restart the hold timer.
                    self._pout_peak = pout_raw
                    self._pout_peak_at = now
                elif (now - self._pout_peak_at) > self._pout_peak_hold_s:
                    # Hold window elapsed — decay toward the live reading at
                    # a constant W/s, scaled by real elapsed time since the
                    # previous frame so the rate is independent of the
                    # sample rate. The max() floor stops it dropping below
                    # the live reading.
                    dt = now - self._pout_peak_prev_tick
                    self._pout_peak = max(
                        pout_raw,
                        self._pout_peak - self._pout_peak_decay_w_per_s * dt,
                    )
                self._pout_peak_prev_tick = now
                self._pout_peak_key = pout_key
                state.p_out_peak = round(self._pout_peak, 1)

                now = time.monotonic()
                self._note_amp_frame(now)
                # The trip log must never cost a state update.
                try:
                    _, capture = self.trip_watch.on_state(
                        state, now, self._last_tune_active)
                    state.alarm_event = self.trip_watch.event
                    if capture and self._loop is not None:
                        self._loop.call_later(CAPTURE_S + 0.1, self._finish_trip)
                except Exception:
                    logger.exception("Trip watch failed on a STATUS frame")
                self._state = state
                self._last_state_at = now
                self._last_csv_raw = raw
                self.on_state_update(state)
        except Exception as e:
            logger.warning(f"CSV parse failed: {e}")
        return True

    def _consume_rcu_frame(self) -> bool:
        """RCU: sync + 0x6A + payload; payload ends at next sync."""
        next_sync = self._find_sync(4)
        if next_sync is None:
            return False
        payload = bytes(self._buffer[4:next_sync])
        del self._buffer[:next_sync]
        self._emit_rcu_frame(payload)
        return True

    def _flush_open_rcu_frame(self) -> None:
        if len(self._buffer) < 4:
            return
        if not (
            self._buffer[0] == 0xAA
            and self._buffer[1] == 0xAA
            and self._buffer[2] == 0xAA
            and self._buffer[3] == RESP_RCU_TYPE
        ):
            return
        payload = bytes(self._buffer[4:])
        self._buffer.clear()
        self._emit_rcu_frame(payload)

    def _note_amp_frame(self, now: float) -> None:
        """Called for every CSV or RCU frame, before its timestamp is set.
        If the amp had been silent past the alive threshold, this frame
        starts a new alive period: the cached CSV frame belongs to the old
        one (possibly before a power cycle, e.g. Oper on the old band), so
        it is dropped. RCU frames alone make ``amp_alive`` true again, and
        STANDBY can take seconds to send a fresh CSV frame."""
        seen = [t for t in (self._last_state_at, self._last_rcu_at) if t != 0.0]
        if seen and now - max(seen) >= self._alive_threshold:
            self._last_csv_raw = None
        if not seen or now - max(seen) >= self._alive_threshold:
            self.trip_watch.note_alive_start(now)

    def _finish_trip(self) -> None:
        """End of a trip capture (spe/trip_watch.py), on the loop. Runs on
        a timer so it also ends when the amp has gone silent."""
        now = time.monotonic()
        seen = max(self._last_state_at, self._last_rcu_at)
        try:
            changed = self.trip_watch.finish(now, now - seen <= _TRIP_ANSWERING)
        except Exception:
            logger.exception("Trip watch failed ending a capture")
            return
        if changed:
            self._state.alarm_event = self.trip_watch.event
            if self._last_csv_raw is not None:
                self._rebroadcast("trip report")

    def _note_temp_unit(self, unit: Optional[str]) -> None:
        """The unit the home screen shows; applied in auto mode."""
        if unit is None:
            return
        if unit != self._amp_temp_unit:
            self._amp_temp_unit = unit
            logger.info("Amp display shows temperatures in °%s%s", unit,
                        "" if self._temp_auto else
                        f" (config fixes °{self.temperature_unit})")
        if self._temp_auto and unit != self.temperature_unit:
            self.temperature_unit = unit
            self._state.temperature_unit = unit
            # Only a state from this alive period goes out again: before
            # the first STATUS frame the cached state is a default one
            # (or an old one), and a client could take it for "amp on".
            if self._last_csv_raw is not None:
                self._rebroadcast("unit change")

    def _emit_rcu_frame(self, payload: bytes) -> None:
        # Stamp liveness unconditionally — even with no RCU consumer
        # subscribed, an arrived frame still proves the amp is alive.
        now = time.monotonic()
        self._note_amp_frame(now)
        self._last_rcu_at = now
        home = parse_home_screen(payload)
        if home is not None and home[1] == "FLEX" and home[0] != self.flex_input:
            self.flex_input = home[0]
            logger.info("FlexRadio is on amp input %s (display: CAT FLEX)",
                        self.flex_input)
        try:
            self._note_temp_unit(home_screen_temp_unit(payload))
            menu = menu_page_open(payload)
            if menu != self._last_menu_open:
                self._last_menu_open = menu
                logger.info("Amp display: SET menu %s (indicator byte %02X)",
                            "open" if menu else "closed",
                            payload[4] if len(payload) > 4 else 0)
        except Exception:
            logger.exception("Reading the display frame failed")
        # Track the TUNE LED state directly from the RCU LCD frame —
        # byte 4 bit 6 (mask 0x40). CLEAR = LED on (amp is in TUNE
        # mode, covers both "waiting for carrier" and "ATU sweeping").
        # SET = LED off. Identified 2026-06-19 via labelled-diff
        # capture; see macexpert-spe docs/REVERSE_ENGINEERING.md
        # "Hunting status flags". The Phase-2 tune orchestrator polls
        # ``last_tune_active`` to decide when to start / stop the
        # Flex carrier; the state JSON ``tune_active`` field
        # surfaces it to all WS clients.
        led = indicator_tune_led(payload)
        if led is not None:
            self._last_tune_active = led
        try:
            self.trip_watch.on_screen(payload, self._last_tune_active, now)
        except Exception:
            logger.exception("Trip watch failed on a display frame")
        if self.on_rcu_frame:
            try:
                self.on_rcu_frame(payload)
            except Exception as e:
                logger.warning(f"RCU frame emit failed: {e}")
        if self._rcu_listeners:
            frame = _RCU_HEADER + payload
            for listener in list(self._rcu_listeners):
                try:
                    listener(frame)
                except Exception as e:
                    logger.warning(f"RCU listener failed: {e}")
