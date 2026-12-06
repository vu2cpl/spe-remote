"""Stuck-output recovery in SerialHandler (runnable directly or via pytest).

    python3 tests/test_write_stall.py      # needs pyserial + pyyaml

Replays the 2026-12-06 fault: under ~1.2 kW of RF the FTDI's write URB
stopped (kernel "write_bulk_callback - urb stopped: -32"), the queued bytes
never left, and port.flush() (tcdrain, no timeout) blocked the event loop
for good: the WebSocket, HTTP and the TCP pass-through all froze. The fake
port below can do the three things the real one did or could do:

  * writes that queue up and never leave (out_waiting only grows),
  * a close that waits for those bytes, like the kernel's closing_wait,
  * a new open that waits for that close, like the tty lock.

Each scenario runs a ticker on the event loop and fails if it ever stalls,
and the fake port's flush() counts calls so the test fails if it is used.
"""
import asyncio
import logging
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import serial  # noqa: E402

import spe.serial_handler as sh_mod  # noqa: E402
from spe.protocol import CMD_RCU_OFF  # noqa: E402

sh_mod._WATCHDOG_TICK = 0.05
sh_mod._OUT_STUCK_AFTER = 0.3
sh_mod._STALL_REOPEN_MAX = 1.2
DRAIN = 0.005          # a healthy port sends a packet this long after write()
CLOSE_WAIT = 0.8       # stands in for closing_wait (30 s) on a stuck port
MAX_LOOP_GAP = 0.25    # the event loop must never stall longer than this

EVENTS = []            # ("hupcl", n, on) / ("close", n) / ("open", n, dtr, rts)


def fake_set_hupcl(port, on):
    EVENTS.append(("hupcl", port.n, on))


class FakeAmp:
    def __init__(self):
        self.tx_stuck = False      # write side stopped: bytes never leave
        self.rx_stuck = False      # read side stopped: reads come back empty
        self.chatter = True        # the amp sends bytes without being asked
        self.ports = []
        self.sent = bytearray()    # bytes that actually left, in order
        self.flush_calls = 0
        self.lock = threading.Lock()
        self.closing = threading.Event()
        self.closing.set()         # set = no close in progress


class FakePort:
    amp = None

    def __init__(self, port=None, baudrate=None, timeout=0.05, write_timeout=None):
        self.timeout = timeout
        self.port = None
        self.dtr = True
        self.rts = True
        self.is_open = False
        self.fd = -1
        self._queue = []           # [(time written, bytes)]
        self._qlock = threading.Lock()
        with FakePort.amp.lock:
            self.n = len(FakePort.amp.ports)
            FakePort.amp.ports.append(self)
        if port is not None:
            self.port = port
            self.open()

    def open(self):
        # Like the tty lock: an open waits while another handle is closing.
        FakePort.amp.closing.wait(5)
        self.is_open = True
        EVENTS.append(("open", self.n, self.dtr, self.rts))

    def _drain(self):
        if FakePort.amp.tx_stuck:
            return
        now = time.monotonic()
        with self._qlock:
            while self._queue and now - self._queue[0][0] >= DRAIN:
                FakePort.amp.sent.extend(self._queue.pop(0)[1])

    @property
    def out_waiting(self):
        self._drain()
        with self._qlock:
            return sum(len(b) for _, b in self._queue)

    def write(self, data):
        if not self.is_open:
            raise serial.SerialException("closed")
        with self._qlock:
            self._queue.append((time.monotonic(), bytes(data)))
        return len(data)

    def flush(self):
        FakePort.amp.flush_calls += 1      # must never be called

    def read(self, n):
        time.sleep(self.timeout)
        if not self.is_open:
            raise TypeError("'NoneType' object cannot be interpreted as an integer")
        amp = FakePort.amp
        if amp.rx_stuck or not amp.chatter:
            return b""
        return b"\x55"

    def cancel_read(self):
        pass

    def close(self):
        if not self.is_open:
            return
        if self.out_waiting:
            # Like the kernel: wait (up to closing_wait) for unsent bytes.
            FakePort.amp.closing.clear()
            time.sleep(CLOSE_WAIT)
            FakePort.amp.closing.set()
        self.is_open = False
        EVENTS.append(("close", self.n))


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def make_handler(stall_reopen):
    serial_cfg = SimpleNamespace(port="/dev/fake", baudrate=115200, debug_raw_log="")
    polling = SimpleNamespace(tx_interval=0.02, idle_interval=0.02,
                              stall_reopen=stall_reopen)
    return sh_mod.SerialHandler(serial_cfg, polling, lambda st: None)


class LoopTicker:
    """Measures the longest gap between event-loop wake-ups."""

    def __init__(self):
        self.max_gap = 0.0
        self._task = asyncio.ensure_future(self._run())

    async def _run(self):
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.02)
            now = time.monotonic()
            self.max_gap = max(self.max_gap, now - last)
            last = now

    async def stop(self):
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass


async def wait_for(cond, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


async def finish(h, task):
    await h.stop()
    task.cancel()
    try:
        await task
    except BaseException:
        pass


def setup():
    amp = FakeAmp()
    FakePort.amp = amp
    EVENTS.clear()
    log = LogCapture()
    logging.getLogger("spe.serial_handler").addHandler(log)
    return amp, log


def teardown(log):
    logging.getLogger("spe.serial_handler").removeHandler(log)


async def scenario_stuck_output_reopens_and_loop_runs():
    """Writes stop leaving while the amp still talks: the loop keeps running,
    the port is reopened with DTR/RTS kept, and the slow close and the
    waiting open both happen off the loop."""
    amp, log = setup()
    h = make_handler(stall_reopen=30)          # the silence path stays out of it
    task = asyncio.ensure_future(h.start())
    ticker = LoopTicker()
    assert await wait_for(lambda: len(amp.sent) >= 12, 2), "no healthy writes"
    amp.ports[0].dtr, amp.ports[0].rts = True, False   # as after power ON

    amp.tx_stuck = True
    assert await wait_for(lambda: len(amp.ports) == 2 and amp.ports[1].is_open, 4), \
        f"no reopen: reopens={h.stall_reopens} events={EVENTS} log={log.lines}"
    amp.tx_stuck = False                       # the new handle works
    i_clear = EVENTS.index(("hupcl", 0, False))
    i_open = EVENTS.index(("open", 1, True, False))
    i_close = EVENTS.index(("close", 0))
    # HUPCL cleared before anything else; the new port has the old lines; the
    # new open could only finish after the slow close (the "tty lock").
    assert i_clear < i_close < i_open, EVENTS
    assert any("Serial output stuck" in m and "DTR=1 RTS=0 kept" in m
               for m in log.lines), log.lines

    sent_before = len(amp.sent)
    await asyncio.sleep(0.8)
    assert len(amp.sent) > sent_before, "writes do not flow after the reopen"
    assert h.stall_reopens == 1, h.stall_reopens
    assert amp.flush_calls == 0, "port.flush() was called"
    assert ticker.max_gap < MAX_LOOP_GAP, f"event loop stalled {ticker.max_gap:.2f} s"
    await ticker.stop()
    await finish(h, task)
    teardown(log)


async def scenario_write_and_read_stall_recovers():
    """The 2026-12-06 case: write and read URBs both stopped."""
    amp, log = setup()
    h = make_handler(stall_reopen=0.6)
    task = asyncio.ensure_future(h.start())
    ticker = LoopTicker()
    assert await wait_for(lambda: len(amp.sent) >= 12, 2)
    amp.tx_stuck = amp.rx_stuck = True
    assert await wait_for(lambda: len(amp.ports) >= 2, 4), \
        f"no reopen: events={EVENTS} log={log.lines}"
    amp.tx_stuck = amp.rx_stuck = False
    assert await wait_for(lambda: amp.ports[-1].is_open and h._port is amp.ports[-1], 4)
    assert amp.flush_calls == 0
    assert ticker.max_gap < MAX_LOOP_GAP, f"event loop stalled {ticker.max_gap:.2f} s"
    await ticker.stop()
    await finish(h, task)
    teardown(log)


async def scenario_stuck_output_backs_off():
    """Writes that stay stuck do not reopen every 0.3 s for ever, although
    the amp keeps talking (which resets the silence backoff)."""
    amp, log = setup()
    h = make_handler(stall_reopen=30)
    task = asyncio.ensure_future(h.start())
    assert await wait_for(lambda: len(amp.sent) >= 12, 2)
    amp.tx_stuck = True
    await asyncio.sleep(5.0)
    # Each cycle also waits CLOSE_WAIT for the slow close. Without backoff:
    # reopens at ~0.3, 1.45, 2.6, 3.75, 4.9 s (5); with 0.3, 0.6, 1.2: 3.
    assert 1 <= h.stall_reopens <= 3, h.stall_reopens
    amp.tx_stuck = False
    await finish(h, task)
    teardown(log)


async def scenario_healthy_busy_port_never_trips():
    """A healthy port polled every 20 ms often shows bytes in flight, but
    they always move, so it is never taken for stuck."""
    amp, log = setup()
    h = make_handler(stall_reopen=30)
    task = asyncio.ensure_future(h.start())
    ticker = LoopTicker()
    await asyncio.sleep(2.5)
    assert h.stall_reopens == 0, (h.stall_reopens, log.lines)
    assert len(amp.ports) == 1
    assert len(amp.sent) > 200, len(amp.sent)
    assert amp.flush_calls == 0
    assert ticker.max_gap < MAX_LOOP_GAP
    await ticker.stop()
    await finish(h, task)
    teardown(log)


async def scenario_stop_lets_rcu_off_leave():
    """stop() no longer flushes, but still lets RCU_OFF reach the amp."""
    amp, log = setup()
    h = make_handler(stall_reopen=30)
    task = asyncio.ensure_future(h.start())
    assert await wait_for(lambda: len(amp.sent) >= 12, 2)
    await finish(h, task)
    assert bytes(amp.sent).endswith(CMD_RCU_OFF), bytes(amp.sent[-12:]).hex()
    assert amp.flush_calls == 0
    teardown(log)


def main():
    real_serial = sh_mod.serial.Serial
    real_hupcl = sh_mod._set_hupcl
    sh_mod.serial.Serial = FakePort
    sh_mod._set_hupcl = fake_set_hupcl
    try:
        for sc in (scenario_stuck_output_reopens_and_loop_runs,
                   scenario_write_and_read_stall_recovers,
                   scenario_stuck_output_backs_off,
                   scenario_healthy_busy_port_never_trips,
                   scenario_stop_lets_rcu_off_leave):
            asyncio.run(sc())
            print(f"  ok  {sc.__name__}")
    finally:
        sh_mod.serial.Serial = real_serial
        sh_mod._set_hupcl = real_hupcl
    print("All write-stall tests passed.")


def test_write_stall():
    main()


if __name__ == "__main__":
    main()
