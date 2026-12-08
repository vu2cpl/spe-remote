"""Raw-TCP pass-through (spe/tcp_passthrough.py) over real localhost sockets.

    python3 tests/test_tcp_passthrough.py      # no hardware, no dependencies

A fake serial handler stands in for SerialHandler (last_csv_frame,
amp_alive, send_command, add_rcu_listener). Covers: REQUEST answered from
cache, bursts coalesced, silence when there is no frame or the amp is not
alive, every command forwarded exactly once (and REQUEST / RCU never),
noise and telnet negotiation dropped with resync, RCU fan-out and its
subscription, a stuck RCU client dropped, power_off through the
PowerController (only with allow_power_off; refused and logged by default),
OPERATE / TUNE refused while a tune cycle runs, TCP keepalive on accepted
sockets, max_clients, and stop().
"""
import asyncio
import logging
import random
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import spe.tcp_passthrough as tp  # noqa: E402
from spe.protocol import (  # noqa: E402
    CMD_RCU_OFF, CMD_RCU_ON, CMD_REQUEST, COMMANDS)

INF = float("inf")
THRESHOLD = 3.0
FAILURES = []


def check(label, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {label}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def has(self, level, text):
        return any(r.levelno == level and text in r.getMessage()
                   for r in self.records)


LOG = LogCapture()
tp.logger.addHandler(LOG)
tp.logger.setLevel(logging.DEBUG)
tp.logger.propagate = False


class FakeHandler:
    def __init__(self):
        self.last_csv_frame = None
        self.last_state_age = INF
        self.last_rcu_age = INF
        self.commands = []
        self.listeners = []

    def amp_alive(self, threshold):
        return min(self.last_state_age, self.last_rcu_age) < threshold

    def send_command(self, name):
        self.commands.append(name)

    def add_rcu_listener(self, callback):
        self.listeners.append(callback)

    def emit_rcu(self, frame):
        for callback in self.listeners:
            callback(frame)


class FakeTune:
    def __init__(self):
        self.is_running = False


class FakePower:
    def __init__(self):
        self.off_calls = 0

    async def power_off(self):
        self.off_calls += 1
        return True


def csv_frame(watts="0000"):
    line = (f",13K,S,R,x,1,04,1a,0r,L,{watts}, 0.00, 0.00, 0.0, 0.0,"
            f" 33,000,000,N,N,").encode("ascii").ljust(67, b" ")
    # Checksum, then ", CR LF": the 76-byte layout of a live 1.5K-FA.
    return b"\xAA\xAA\xAA\x43" + line + b"\x12\x34,\r\n"


FRAME = csv_frame()
RCU = b"\xAA\xAA\xAA\x6A" + bytes(range(1, 90))
PKT = {name: packet for name, packet in COMMANDS.items()}


async def make(max_clients=4, alive=True, frame=FRAME, power=None,
               allow_power_off=True, tune=None):
    handler = FakeHandler()
    handler.last_csv_frame = frame
    if alive:
        handler.last_state_age = 0.5
    server = tp.TcpPassthroughServer(
        handler, host="127.0.0.1", port=0, max_clients=max_clients,
        amp_alive_threshold=THRESHOLD, power_controller=power,
        allow_power_off=allow_power_off, tune_orchestrator=tune)
    handler.add_rcu_listener(server.on_rcu_frame)
    await server.start()
    return server, handler


async def connect(server):
    return await asyncio.open_connection("127.0.0.1", server.port)


async def wait_until(pred, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


async def silent(reader, timeout=0.3):
    """True iff nothing arrives within ``timeout`` and the link stays up."""
    try:
        await asyncio.wait_for(reader.read(4096), timeout)
    except asyncio.TimeoutError:
        return True
    return False


async def closed(reader, timeout=1.0):
    """True iff the server ends the connection within ``timeout``."""
    try:
        data = await asyncio.wait_for(reader.read(4096), timeout)
    except asyncio.TimeoutError:
        return False
    except (ConnectionError, OSError):
        return True
    return data == b""


async def close(writer):
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass


# ---------------------------------------------------------------------------

def t0_packet_table():
    names = {}
    for name, packet in COMMANDS.items():
        names.setdefault(packet, []).append(name)
    shared = {p: n for p, n in names.items() if len(n) > 1}
    check("t0 every shared packet has exactly one non-alias name",
          all(len([n for n in ns if n not in tp._ALIASES]) == 1
              for ns in shared.values()), str(shared))
    check("t0 FORWARD covers every command except RCU on/off",
          set(tp.FORWARD) == set(COMMANDS.values()) - {CMD_RCU_ON, CMD_RCU_OFF})
    check("t0 power_level packet forwards as power_level, not gain",
          tp.FORWARD[PKT["power_level"]] == "power_level")
    check("t0 REQUEST is not forwarded", CMD_REQUEST not in tp.FORWARD)

    buf = bytearray(b"\x01\x02" + PKT["oper"] + b"\x55\x55")
    check("t0 take_packets finds the packet after noise",
          tp.take_packets(buf) == [PKT["oper"]])
    check("t0 take_packets keeps a trailing partial sync", buf == b"\x55\x55",
          buf.hex())
    buf = bytearray(b"\x55\x55\x55\x01")
    check("t0 take_packets waits for a partial packet",
          tp.take_packets(buf) == [] and buf == b"\x55\x55\x55\x01")
    buf = bytearray(b"\x55\x55\x55\x01" + PKT["tune"])
    check("t0 torn packet then a real one: the real one is found",
          tp.take_packets(buf) == [PKT["tune"]], buf.hex())
    check("t0 imports neither tornado, yaml nor serial",
          not {"tornado", "yaml", "serial"} & set(sys.modules),
          str({"tornado", "yaml", "serial"} & set(sys.modules)))


async def t1_request_answered_from_cache():
    server, handler = await make()
    r, w = await connect(server)
    w.write(CMD_REQUEST)
    data = await asyncio.wait_for(r.readexactly(len(FRAME)), 1.0)
    check("t1 REQUEST gets the cached frame byte for byte", data == FRAME)
    check("t1 and nothing more", await silent(r))
    check("t1 REQUEST never forwarded", handler.commands == [], str(handler.commands))
    await close(w)
    await server.stop()


async def t2_burst_coalesced():
    server, _ = await make()
    r, w = await connect(server)
    w.write(CMD_REQUEST * 3)
    data = await asyncio.wait_for(r.readexactly(len(FRAME)), 1.0)
    check("t2 three REQUESTs in one write: one frame", data == FRAME)
    check("t2 no second frame", await silent(r))
    await close(w)
    await server.stop()


async def t3_silence():
    server, _ = await make(frame=None)
    r, w = await connect(server)
    w.write(CMD_REQUEST)
    check("t3 no frame yet: silent", await silent(r))
    await close(w)
    await server.stop()

    server, handler = await make(alive=False)
    handler.last_state_age = THRESHOLD
    handler.last_rcu_age = THRESHOLD + 1
    r, w = await connect(server)
    w.write(CMD_REQUEST)
    check("t3 amp not alive (both ages >= threshold): silent", await silent(r))

    handler.last_state_age = 30.0      # STANDBY: CSV old, RCU fresh
    handler.last_rcu_age = 0.4
    w.write(CMD_REQUEST)
    data = await asyncio.wait_for(r.readexactly(len(FRAME)), 1.0)
    check("t3 old CSV + fresh RCU: the frame", data == FRAME)
    await close(w)
    await server.stop()


async def t4_commands_forwarded():
    server, handler = await make()
    r, w = await connect(server)
    expected = [n for n in COMMANDS
                if n not in tp._ALIASES and n not in ("rcu_on", "rcu_off")]
    w.write(b"".join(PKT[n] for n in expected))
    w.write(CMD_REQUEST + CMD_RCU_ON + CMD_RCU_OFF)
    await wait_until(lambda: len(handler.commands) >= len(expected))
    await asyncio.sleep(0.1)
    check("t4 every command forwarded once, in order",
          handler.commands == expected, str(handler.commands))
    check("t4 REQUEST / RCU_ON / RCU_OFF never forwarded",
          not {"rcu_on", "rcu_off", "gain"} & set(handler.commands))
    check("t4 forwarded command logged at INFO with the peer",
          LOG.has(logging.INFO, "Raw TCP command from 127.0.0.1:"))
    await close(w)
    await server.stop()


async def t4b_power_off_through_power_controller():
    power = FakePower()
    server, handler = await make(power=power)
    r, w = await connect(server)
    w.write(PKT["power_off"] + PKT["oper"])
    await wait_until(lambda: power.off_calls == 1 and handler.commands)
    check("t4b power_off goes to PowerController.power_off",
          power.off_calls == 1, str(power.off_calls))
    check("t4b and not to send_command", handler.commands == ["oper"],
          str(handler.commands))
    await close(w)
    await server.stop()


async def t4c_power_off_refused_by_default():
    power = FakePower()
    handler = FakeHandler()
    handler.last_csv_frame = FRAME
    handler.last_state_age = 0.5
    server = tp.TcpPassthroughServer(       # no allow_power_off: the default
        handler, host="127.0.0.1", port=0, amp_alive_threshold=THRESHOLD,
        power_controller=power)
    await server.start()
    r, w = await connect(server)
    w.write(PKT["power_off"] + PKT["display"])
    await wait_until(lambda: handler.commands == ["display"])
    await asyncio.sleep(0.05)
    check("t4c power_off refused by default: PowerController not called",
          power.off_calls == 0, str(power.off_calls))
    check("t4c and not sent either", handler.commands == ["display"],
          str(handler.commands))
    check("t4c refusal logged once, naming the client",
          sum(1 for rec in LOG.records
              if "power_off refused" in rec.getMessage()
              and "127.0.0.1:" in rec.getMessage()) == 1)
    await close(w)
    await server.stop()

    server, handler = await make(power=None, allow_power_off=False)
    r, w = await connect(server)
    w.write(PKT["power_off"] + PKT["left"])
    await wait_until(lambda: handler.commands == ["left"])
    await asyncio.sleep(0.05)
    check("t4c refused without a PowerController too (never send_command)",
          handler.commands == ["left"], str(handler.commands))
    await close(w)
    await server.stop()


async def t4d_tune_conflicts_refused():
    tune = FakeTune()
    server, handler = await make(tune=tune)
    r, w = await connect(server)
    tune.is_running = True
    before = len(LOG.records)
    w.write(PKT["oper"] + PKT["tune"] + PKT["display"])
    await wait_until(lambda: handler.commands == ["display"])
    await asyncio.sleep(0.05)
    check("t4d OPERATE and TUNE refused while a tune runs; others pass",
          handler.commands == ["display"], str(handler.commands))
    refused = [rec for rec in LOG.records[before:]
               if "refused while a tune cycle is running" in rec.getMessage()]
    check("t4d one WARNING line per refused command",
          len(refused) == 2 and all(rec.levelno == logging.WARNING
                                     for rec in refused), str(len(refused)))
    w.write(CMD_REQUEST)
    data = await asyncio.wait_for(r.readexactly(len(FRAME)), 1.0)
    check("t4d REQUEST still answered during the tune", data == FRAME)
    tune.is_running = False
    w.write(PKT["oper"] + PKT["tune"])
    await wait_until(lambda: len(handler.commands) == 3)
    check("t4d after the tune: forwarded again",
          handler.commands == ["display", "oper", "tune"], str(handler.commands))
    await close(w)
    await server.stop()


async def t4e_keepalive():
    server, _ = await make()
    r, w = await connect(server)
    await wait_until(lambda: server.client_count == 1)
    client = next(iter(server._clients))
    sock = client.writer.get_extra_info("socket")
    check("t4e SO_KEEPALIVE set on the accepted socket",
          sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0)
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(
        socket, "TCP_KEEPALIVE", 0x10 if sys.platform == "darwin" else None)
    if idle is not None:
        check("t4e keepalive idle time set",
              sock.getsockopt(socket.IPPROTO_TCP, idle) == tp._KEEPALIVE_IDLE)
    if hasattr(socket, "TCP_KEEPCNT"):
        check("t4e keepalive probe count set",
              sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT)
              == tp._KEEPALIVE_COUNT)
    tp._set_keepalive(None)                 # no socket: a no-op, no raise
    check("t4e _set_keepalive(None) is a no-op", True)
    await close(w)
    await server.stop()


async def t5_noise_dropped():
    server, handler = await make()
    r, w = await connect(server)
    rnd = random.Random(7)
    noise = bytes(b for b in rnd.randbytes(600) if b != 0x55)
    bad = [
        b"\x55\x55\x55\x01\x0D\x0E",          # bad checksum
        b"\x55\x55\x55\x02\x0D\x0D\x0D",      # CNT 2
        b"\x55\x55\x55\x01\x99\x99",          # unknown code
        b"\xFF\xFB\x2C",                      # telnet WILL COM-PORT-OPTION
        b"\xFF\xFD\x01\xFF\xFB\x03",          # more telnet negotiation
        noise,
    ]
    for chunk in bad:
        w.write(chunk)
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)
    check("t5 bad checksum, CNT 2, unknown code, telnet, noise: nothing forwarded",
          handler.commands == [], str(handler.commands))
    check("t5 and no reply", await silent(r, 0.2))

    w.write(noise[:50] + PKT["display"])          # same write as noise
    await wait_until(lambda: handler.commands == ["display"])
    check("t5 valid packet right after noise is forwarded (resync)",
          handler.commands == ["display"], str(handler.commands))

    w.write(b"\x55\x55" + PKT["left"])            # extra sync bytes
    w.write(b"\x55\x55\x55\x01")                  # torn packet...
    w.write(PKT["right"])                         # ...then a real one
    w.write(PKT["set"][:3])                       # split across writes
    await asyncio.sleep(0.05)
    w.write(PKT["set"][3:])
    await wait_until(lambda: len(handler.commands) >= 4)
    check("t5 extra syncs, torn packet and split packet all resync",
          handler.commands == ["display", "left", "right", "set"],
          str(handler.commands))

    w.write(CMD_REQUEST[:2])
    await asyncio.sleep(0.05)
    w.write(CMD_REQUEST[2:])
    data = await asyncio.wait_for(r.readexactly(len(FRAME)), 1.0)
    check("t5 REQUEST split across writes still answered", data == FRAME)
    await close(w)
    await server.stop()


async def t6_rcu_fanout():
    server, handler = await make()
    ra, wa = await connect(server)
    rb, wb = await connect(server)
    await wait_until(lambda: server.client_count == 2)
    wa.write(CMD_RCU_ON)
    ok = await wait_until(lambda: server.rcu_subscriber_count == 1)
    check("t6 RCU_ON subscribes", ok)
    handler.emit_rcu(RCU)
    data = await asyncio.wait_for(ra.readexactly(len(RCU)), 1.0)
    check("t6 subscribed client gets the RCU frame verbatim", data == RCU)
    check("t6 unsubscribed client gets nothing", await silent(rb))

    wa.write(CMD_RCU_OFF)
    ok = await wait_until(lambda: server.rcu_subscriber_count == 0)
    check("t6 RCU_OFF unsubscribes", ok)
    handler.emit_rcu(RCU)
    check("t6 after RCU_OFF: nothing", await silent(ra))
    check("t6 RCU on/off never forwarded", handler.commands == [])
    await close(wa)
    await close(wb)
    await server.stop()


async def t6b_stuck_rcu_client_dropped():
    saved = tp._MAX_PENDING
    tp._MAX_PENDING = 4096
    try:
        server, handler = await make()
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect(("127.0.0.1", server.port))
        sock.setblocking(False)
        rs, ws = await asyncio.open_connection(sock=sock)   # never reads
        rh, wh = await connect(server)
        ws.write(CMD_RCU_ON)
        wh.write(CMD_RCU_ON)
        await wait_until(lambda: server.rcu_subscriber_count == 2)

        got = bytearray()

        async def drain_healthy():
            while True:
                chunk = await rh.read(65536)
                if not chunk:
                    return
                got.extend(chunk)

        reader_task = asyncio.ensure_future(drain_healthy())
        big = b"\xAA\xAA\xAA\x6A" + bytes(4096)
        for _ in range(4000):
            handler.emit_rcu(big)
            await asyncio.sleep(0)
            if server.client_count < 2:
                break
        check("t6b client that never reads is dropped", server.client_count == 1,
              str(server.client_count))
        check("t6b drop logged at WARNING",
              LOG.has(logging.WARNING, "is not reading RCU frames"))
        handler.emit_rcu(RCU)
        await wait_until(lambda: got.endswith(RCU))
        check("t6b reading client still connected and served",
              got[:len(big)] == big and got.endswith(RCU), str(len(got)))
        reader_task.cancel()
        await close(wh)
        ws.close()
        await server.stop()
    finally:
        tp._MAX_PENDING = saved


async def t7_max_clients():
    server, _ = await make(max_clients=2)
    r1, w1 = await connect(server)
    r2, w2 = await connect(server)
    await wait_until(lambda: server.client_count == 2)
    r3, w3 = await connect(server)
    check("t7 connection over max_clients is closed", await closed(r3))
    check("t7 refusal logged at WARNING", LOG.has(logging.WARNING, "refusing"))
    check("t7 still two clients", server.client_count == 2)
    await close(w1)
    ok = await wait_until(lambda: server.client_count == 1)
    check("t7 disconnect frees the slot", ok)
    r4, w4 = await connect(server)
    await wait_until(lambda: server.client_count == 2)
    w4.write(CMD_REQUEST)
    data = await asyncio.wait_for(r4.readexactly(len(FRAME)), 1.0)
    check("t7 new client in the freed slot is served", data == FRAME)
    check("t7 connect / disconnect logged at INFO",
          LOG.has(logging.INFO, "Raw TCP client connected")
          and LOG.has(logging.INFO, "Raw TCP client disconnected"))
    for w in (w2, w3, w4):
        await close(w)
    await server.stop()


async def t8_stop():
    server, _ = await make()
    port = server.port
    r1, w1 = await connect(server)
    r2, w2 = await connect(server)
    await wait_until(lambda: server.client_count == 2)
    try:
        await asyncio.wait_for(server.stop(), 3.0)
        returned = True
    except asyncio.TimeoutError:
        returned = False
    check("t8 stop() returns", returned)
    check("t8 clients closed", await closed(r1) and await closed(r2))
    check("t8 no clients left", server.client_count == 0)
    try:
        _, w = await asyncio.open_connection("127.0.0.1", port)
        refused = False
        await close(w)
    except OSError:
        refused = True
    check("t8 no longer listening", refused)
    await server.stop()                     # idempotent
    check("t8 second stop() is a no-op", True)


async def main():
    t0_packet_table()
    await t1_request_answered_from_cache()
    await t2_burst_coalesced()
    await t3_silence()
    await t4_commands_forwarded()
    await t4b_power_off_through_power_controller()
    await t4c_power_off_refused_by_default()
    await t4d_tune_conflicts_refused()
    await t4e_keepalive()
    await t5_noise_dropped()
    await t6_rcu_fanout()
    await t6b_stuck_rcu_client_dropped()
    await t7_max_clients()
    await t8_stop()


asyncio.run(main())
if FAILURES:
    print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
    sys.exit(1)
print("ALL PASS")
