"""SerialHandler keeps the amp's frames byte for byte (raw-TCP pass-through).

    python3 tests/test_serial_raw_frames.py     # no hardware, no dependencies

Feeds synthetic CSV and RCU frames through ``_ingest_chunk``, the path the
reader thread's bytes take, and checks that ``last_csv_frame`` and the RCU
listeners get exactly the bytes that went in, that a CSV frame failing
``parse_status`` leaves ``last_csv_frame`` alone, and that the WebSocket
side (``on_state_update`` / ``on_rcu_frame`` with the bare payload) is
unchanged. pyserial and spe.config (PyYAML) are stubbed out.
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

from spe.serial_handler import SerialHandler  # noqa: E402

FAILURES = []


def check(label, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {label}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


def csv_frame(op="S", tx="R", watts="0000") -> bytes:
    """A 75-byte CSV status frame shaped like a 1.3K-FA's."""
    line = (f",13K,{op},{tx},x,1,04,1a,0r,L,{watts}, 0.00, 0.00, 0.0, 0.0,"
            f" 33,000,000,N,N,")
    payload = line.encode("ascii").ljust(67, b" ")
    assert len(payload) == 67, len(payload)
    chk = sum(payload)
    return b"\xAA\xAA\xAA\x43" + payload + bytes([chk & 0xFF, chk >> 8 & 0xFF]) + b"\r\n"


def rcu_frame(seed: int, length: int = 40) -> bytes:
    payload = bytes((seed + 7 * i) % 0xA0 for i in range(length))   # never AA
    return b"\xAA\xAA\xAA\x6A" + payload


def make(on_rcu=True):
    states, payloads = [], []
    handler = SerialHandler(
        serial_config=SimpleNamespace(port="/dev/null", baudrate=115200,
                                      debug_raw_log=""),
        polling_config=SimpleNamespace(stall_reopen=15.0, tx_interval=0.2,
                                       idle_interval=1.0),
        on_state_update=states.append,
        on_rcu_frame=payloads.append if on_rcu else None,
    )
    return handler, states, payloads


# 1. CSV frame in one chunk ------------------------------------------------
h, states, _ = make()
check("1 last_csv_frame is None before any frame", h.last_csv_frame is None)
f1 = csv_frame()
h._ingest_chunk(f1)
check("1 one state parsed", len(states) == 1, str(states))
check("1 last_csv_frame equals the frame byte for byte", h.last_csv_frame == f1,
      repr(h.last_csv_frame))
check("1 frame is 75 bytes", len(h.last_csv_frame or b"") == 75)

# 2. CSV frame split over three chunks, after leading noise ------------------
h, states, _ = make()
f2 = csv_frame(op="O", watts="0123")
h._ingest_chunk(b"\x00\x13" + f2[:10])
h._ingest_chunk(f2[10:50])
check("2 nothing stored before the frame is complete", h.last_csv_frame is None)
h._ingest_chunk(f2[50:])
check("2 split frame stored byte for byte", h.last_csv_frame == f2)
check("2 state is Oper", states and states[-1].op_status == "Oper")

# 3. A frame parse_status rejects leaves the previous one ------------------
h, states, _ = make()
good = csv_frame()
h._ingest_chunk(good)
bad = csv_frame(op="X")              # op field outside {O, S}: dropped
h._ingest_chunk(bad)
check("3 rejected frame did not broadcast", len(states) == 1, str(len(states)))
check("3 last_csv_frame still the last clean frame", h.last_csv_frame == good)
h2, _, _ = make()
h2._ingest_chunk(bad)
check("3 rejected first frame leaves None", h2.last_csv_frame is None)

# 4. RCU frame ended by the next sync ---------------------------------------
h, states, payloads = make()
got = []
h.add_rcu_listener(got.append)
r1 = rcu_frame(1)
f4 = csv_frame()
h._ingest_chunk(r1 + f4)
check("4 listener got the RCU frame byte for byte", got == [r1],
      repr(got))
check("4 on_rcu_frame still gets the bare payload", payloads == [r1[4:]])
check("4 the CSV frame after it was parsed too", h.last_csv_frame == f4)

# 5. RCU frame flushed by the quiet-period path -----------------------------
h, _, payloads = make()
got = []
h.add_rcu_listener(got.append)
r2 = rcu_frame(2, length=60)
h._ingest_chunk(r2)
check("5 open RCU frame not emitted yet", got == [])
h._flush_open_rcu_frame()
check("5 flushed frame byte for byte", got == [r2], repr(got))
check("5 on_rcu_frame payload on flush", payloads == [r2[4:]])

# 6. A failing listener stops nothing else; listeners need no on_rcu_frame --
h, _, payloads = make()
got = []


def boom(frame):
    raise RuntimeError("listener bug")


h.add_rcu_listener(boom)
h.add_rcu_listener(got.append)
r3 = rcu_frame(3)
h._ingest_chunk(r3 + csv_frame())
check("6 second listener still called", got == [r3])
check("6 on_rcu_frame still called", payloads == [r3[4:]])
h, _, _ = make(on_rcu=False)
got = []
h.add_rcu_listener(got.append)
h._ingest_chunk(r3 + csv_frame())
check("6 listener called with on_rcu_frame unset", got == [r3])
check("6 RCU liveness still stamped", h.last_rcu_age < 1.0)

# 7. The real 1.5K-FA layout: checksum, then ", CR LF" (76 bytes) ----------
# Captured from a live 1.5K-FA in STANDBY on 2026-12-06 (75 bytes as the
# old framer stored them) plus the LF that framer used to drop.
LIVE = bytes.fromhex(
    "aaaaaa432c3135542c532c522c412c312c30352c32612c30722c482c303030302c20"
    "302e30302c20302e30302c20302e302c20302e302c2032362c3030302c3030302c4e"
    "2c4e2c3f0d2c0d") + b"\n"
check("7 fixture: 76 bytes, checksum then 2C 0D 0A",
      len(LIVE) == 76 and LIVE[71] + 256 * LIVE[72] == sum(LIVE[4:71])
      and LIVE[73:] == b",\r\n")
h, states, _ = make()
h._ingest_chunk(LIVE)
check("7 76-byte frame stored whole, LF included", h.last_csv_frame == LIVE,
      repr(h.last_csv_frame))
check("7 and parsed (Stby, 20m)",
      states and states[-1].op_status == "Stby" and states[-1].band == "20m")

h, states, _ = make()
h._ingest_chunk(LIVE[:75])
check("7 LF not here yet: frame waits", h.last_csv_frame is None and not states)
h._ingest_chunk(LIVE[75:])
check("7 LF in the next chunk completes it", h.last_csv_frame == LIVE)

# A ", CR" frame with no LF must not swallow the next frame's sync.
h, states, _ = make()
no_lf = LIVE[:75]
h._ingest_chunk(no_lf + LIVE)
check("7 ', CR' without LF stays 75 and the next frame is intact",
      len(states) == 2 and h.last_csv_frame == LIVE, f"{len(states)} states")

# Back to back with an RCU frame, as the amp interleaves them.
h, states, _ = make()
got = []
h.add_rcu_listener(got.append)
r4 = rcu_frame(4)
h._ingest_chunk(LIVE + r4 + LIVE)
check("7 76-byte frames around an RCU frame: all exact",
      len(states) == 2 and got == [r4] and h.last_csv_frame == LIVE,
      f"{len(states)} states, rcu {got!r}")

# 8. A power cycle never serves the frame from before it -------------------
# The amp goes silent past amp_alive_threshold (default 3 s), then comes back
# with RCU frames first, as STANDBY does: the old CSV frame must be gone.
h, states, _ = make()
h._ingest_chunk(LIVE)
check("8 frame cached while alive", h.last_csv_frame == LIVE)
h._last_state_at -= 10.0             # 10 s of silence: the amp was off
h._last_rcu_at = 0.0
h._ingest_chunk(rcu_frame(5))
h._flush_open_rcu_frame()            # as the quiet-period path does
check("8 first RCU frame after the silence drops the old CSV frame",
      h.last_csv_frame is None, repr(h.last_csv_frame))
fresh = csv_frame()
h._buffer.clear()
h._ingest_chunk(fresh)
check("8 the next CSV frame is cached again", h.last_csv_frame == fresh)

h, _, _ = make()
h._ingest_chunk(LIVE)
h._last_state_at -= 1.0              # 1 s gap: still the same alive period
h._ingest_chunk(rcu_frame(6))
h._flush_open_rcu_frame()
check("8 a gap under the threshold keeps the frame", h.last_csv_frame == LIVE)

h, _, _ = make()
h._ingest_chunk(LIVE)
h._last_state_at -= 10.0
h._last_rcu_at = 0.0
h._buffer.clear()
second = csv_frame(op="O")
h._ingest_chunk(second)
check("8 a CSV frame after the silence replaces it directly",
      h.last_csv_frame == second)

# 9. send_command is safe from an executor thread --------------------------
import asyncio      # noqa: E402
import threading    # noqa: E402


async def _send_from_thread():
    h, _, _ = make()
    h._loop = asyncio.get_running_loop()
    h._port = SimpleNamespace(is_open=True)   # the port is up
    got = asyncio.ensure_future(h._command_queue.get())
    t = threading.Thread(target=h.send_command, args=("power_off",))
    t.start()
    t.join()
    try:
        cmd = await asyncio.wait_for(got, 1.0)
    except asyncio.TimeoutError:
        cmd = None
    check("9 off-loop send_command wakes the waiting command loop",
          cmd is not None and cmd[-2:] == b"\x0A\x0A", repr(cmd))
    h.send_command("oper")           # on the loop: queued directly
    check("9 on-loop send_command queues at once", h._command_queue.qsize() == 1)
    h._port = None                   # reconnecting / mid stall reopen
    h.send_command("oper")
    t = threading.Thread(target=h.send_command, args=("power_off",))
    t.start()
    t.join()
    await asyncio.sleep(0.05)
    check("9 with no port, commands are dropped, not queued for later",
          h._command_queue.qsize() == 1, str(h._command_queue.qsize()))


asyncio.run(_send_from_thread())

if FAILURES:
    print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
    sys.exit(1)
print("ALL PASS")
