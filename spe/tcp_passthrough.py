"""Raw-TCP pass-through of the SPE Expert's own serial protocol.

An application written for a directly attached amp (AetherSDR in ser2net
raw mode, SPE's Windows software through a virtual COM port, a Mac app
through a virtual port pair) connects here and speaks the amp's binary
protocol, as if it held the serial port. It does not: ``SerialHandler``
stays the only owner of the port, and no client byte ever reaches the wire.
Each command packet a client sends is classified and acted on:

  * REQUEST (``55 55 55 01 90 90``) is answered from cache: the last CSV
    status frame that parsed cleanly, verbatim, while the amp is alive;
    otherwise nothing, as an amp that is off would answer. SPE replies carry
    no tag, so a second poller on the wire would scramble who gets which
    reply; answering from cache means a client polling at 100 ms changes
    nothing on the wire. Several REQUESTs in one read get one frame.
  * RCU_ON / RCU_OFF set or clear this client's subscription to the RCU
    LCD frames the server's own ticker already pulls from the amp. Each
    frame then goes out verbatim (``AA AA AA 6A`` + payload).
  * Any other packet in ``protocol.COMMANDS`` goes through
    ``SerialHandler.send_command`` (``power_off`` through
    ``PowerController.power_off`` when one is given), the same path a
    WebSocket command takes, so it serialises with the polls and RCU ticks.
    Two exceptions, each refused with one log line naming the client:
    SWITCH OFF unless ``allow_power_off`` (off by default: power ON is not
    reachable over TCP, so a TCP app could not undo it), and OPERATE / TUNE
    while the tune orchestrator runs a cycle (an app that polls the amp must
    not fight a sweep).
  * Anything else (bad checksum, CNT other than 1, unknown codes, telnet /
    RFC 2217 negotiation, noise) is dropped; the framer resyncs on the
    next ``55 55 55``.

No authentication: any host that reaches the port can send OPERATE and
TUNE (and SWITCH OFF with ``allow_power_off``). Accepted sockets get TCP
keepalive, so a peer that vanishes without FIN or RST (a Mac that sleeps, a
Wi-Fi drop) is noticed and its ``max_clients`` slot freed. Power ON needs the DTR line, which raw TCP does not carry;
it stays on the WebSocket (``power_on``).

stdlib asyncio only (no tornado, PyYAML or pyserial), so the tests run
without them. Everything runs on the loop that runs ``SerialHandler``'s
callbacks, so ``last_csv_frame`` is read without locks.
"""

from __future__ import annotations  # PEP 604 annotations on Python 3.9

import asyncio
import logging
import socket
import sys
from typing import Optional

from spe.protocol import CMD_RCU_OFF, CMD_RCU_ON, CMD_REQUEST, COMMANDS

logger = logging.getLogger(__name__)

_SYNC = b"\x55\x55\x55"
_PACKET_LEN = 6            # 55 55 55 CNT DATA CHK, CNT = 1 for every command
_READ_SIZE = 256
_WRITE_TIMEOUT = 2.0       # a status reply to a client that stopped reading
# RCU frames are pushed unprompted, without waiting for a drain. A client
# whose unsent backlog passes this is not reading; it is dropped so it
# never holds memory. A reading client's backlog stays near zero.
_MAX_PENDING = 16 * 1024

# COMMANDS names that share their bytes with a canonical name.
_ALIASES = frozenset({"gain"})       # = power_level

# Refused from TCP while a tune cycle runs: they would fight the sweep.
_TUNE_CONFLICTS = frozenset({"oper", "tune"})

# TCP keepalive on accepted sockets: first probe after 60 s idle, then every
# 10 s; 3 unanswered probes (about 90 s in all) drop a peer that vanished
# without FIN or RST. A client that only polls gets nothing unprompted, so
# without this such a peer would hold its slot until a restart.
_KEEPALIVE_IDLE = 60
_KEEPALIVE_INTERVAL = 10
_KEEPALIVE_COUNT = 3


def _set_keepalive(sock) -> None:
    """Turn on TCP keepalive with the timings above where the platform
    allows them (Linux: TCP_KEEPIDLE; macOS: TCP_KEEPALIVE). Best effort:
    an option the platform lacks is skipped."""
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError as e:
        logger.debug(f"SO_KEEPALIVE not set: {e}")
        return
    idle = getattr(socket, "TCP_KEEPIDLE", None)
    if idle is None:
        # macOS names it TCP_KEEPALIVE; Python 3.9 does not export it there.
        idle = getattr(socket, "TCP_KEEPALIVE",
                       0x10 if sys.platform == "darwin" else None)
    for opt, value in ((idle, _KEEPALIVE_IDLE),
                       (getattr(socket, "TCP_KEEPINTVL", None), _KEEPALIVE_INTERVAL),
                       (getattr(socket, "TCP_KEEPCNT", None), _KEEPALIVE_COUNT)):
        if opt is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, opt, value)
        except OSError as e:
            logger.debug(f"TCP keepalive option {opt} not set: {e}")


def _forward_names() -> dict:
    """Packet bytes -> the one command name it is forwarded as. RCU_ON /
    RCU_OFF are excluded: they set the client's subscription and never
    reach the amp, whose RCU state belongs to the server's ticker."""
    names = {}
    for name, packet in COMMANDS.items():
        if name in _ALIASES or packet in (CMD_RCU_ON, CMD_RCU_OFF):
            continue
        names.setdefault(packet, name)
    return names


FORWARD = _forward_names()
_KNOWN = frozenset(FORWARD) | {CMD_REQUEST, CMD_RCU_ON, CMD_RCU_OFF}


def take_packets(buf: bytearray) -> list:
    """Remove every complete, known command packet from ``buf`` and return
    them in order. Bytes that can't start one are dropped; a possible
    partial packet at the end stays in ``buf`` for the next read.

    A 6-byte window at a sync is accepted only if it is a known packet,
    which implies CNT == 1 and CHK == DATA. Anything else advances by one
    byte, so a packet that follows a torn or unknown one is still found.
    """
    packets = []
    while True:
        at = buf.find(_SYNC)
        if at < 0:
            # Keep a trailing 55 or 55 55: it may be the start of a sync.
            keep = 2 if buf.endswith(b"\x55\x55") else 1 if buf.endswith(b"\x55") else 0
            del buf[:len(buf) - keep]
            return packets
        del buf[:at]
        if len(buf) < _PACKET_LEN:
            return packets
        window = bytes(buf[:_PACKET_LEN])
        if window in _KNOWN:
            packets.append(window)
            del buf[:_PACKET_LEN]
        else:
            del buf[:1]


class _Client:
    __slots__ = ("writer", "peer", "task", "rcu")

    def __init__(self, writer: asyncio.StreamWriter, peer: str, task):
        self.writer = writer
        self.peer = peer
        self.task = task
        self.rcu = False


def _peer_name(writer: asyncio.StreamWriter) -> str:
    peer = writer.get_extra_info("peername")
    if isinstance(peer, tuple) and len(peer) >= 2:
        return f"{peer[0]}:{peer[1]}"
    return str(peer)


class TcpPassthroughServer:
    """Serves the amp's serial protocol on a TCP port; see the module doc.

    ``serial_handler`` needs ``last_csv_frame``, ``amp_alive(threshold)``
    and ``send_command(name)``. Register :meth:`on_rcu_frame` with
    ``serial_handler.add_rcu_listener``. ``tune_orchestrator``, when given,
    needs ``is_running``.
    """

    def __init__(
        self,
        serial_handler,
        host: str = "0.0.0.0",
        port: int = 4002,
        max_clients: int = 4,
        amp_alive_threshold: float = 3.0,
        power_controller=None,
        allow_power_off: bool = False,
        tune_orchestrator=None,
    ):
        self._handler = serial_handler
        self._host = host
        self._port = port
        self._max_clients = max(1, int(max_clients))
        self._alive_threshold = amp_alive_threshold
        self._power = power_controller
        self._allow_power_off = bool(allow_power_off)
        self._tune = tune_orchestrator
        self._server: Optional[asyncio.AbstractServer] = None
        self._clients: set = set()
        self._background: set = set()    # power_off tasks, kept referenced

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Listen. Raises OSError if the address can't be bound."""
        self._server = await asyncio.start_server(
            self._on_connect, self._host, self._port)
        logger.info(
            f"Raw TCP pass-through listening on {self._host}:{self.port} "
            f"(max {self._max_clients} clients; answered from the server's "
            f"own polls, no authentication; power off "
            f"{'allowed' if self._allow_power_off else 'refused'})"
        )

    async def stop(self) -> None:
        """Stop listening and close every client. Idempotent."""
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        clients = list(self._clients)
        for client in clients:
            client.writer.transport.abort()
            if client.task is not None:
                client.task.cancel()
        tasks = [c.task for c in clients if c.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(server.wait_closed(), _WRITE_TIMEOUT)
        except asyncio.TimeoutError:
            pass
        logger.info("Raw TCP pass-through stopped")

    @property
    def port(self) -> int:
        """The bound port (useful when started with port 0)."""
        if self._server is not None and self._server.sockets:
            return self._server.sockets[0].getsockname()[1]
        return self._port

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def rcu_subscriber_count(self) -> int:
        return sum(1 for c in self._clients if c.rcu)

    # ------------------------------------------------------------------
    # RCU fan-out (called by SerialHandler on the loop)
    # ------------------------------------------------------------------

    def on_rcu_frame(self, frame: bytes) -> None:
        """Send one whole RCU frame to every subscribed client."""
        for client in list(self._clients):
            if not client.rcu:
                continue
            transport = client.writer.transport
            if transport.is_closing():
                continue
            transport.write(frame)
            if transport.get_write_buffer_size() > _MAX_PENDING:
                logger.warning(
                    f"Raw TCP client {client.peer} is not reading RCU frames "
                    f"({transport.get_write_buffer_size()} bytes unsent); "
                    f"closing it"
                )
                transport.abort()

    # ------------------------------------------------------------------
    # Per-connection
    # ------------------------------------------------------------------

    async def _on_connect(self, reader: asyncio.StreamReader,
                          writer: asyncio.StreamWriter) -> None:
        peer = _peer_name(writer)
        if self._server is None or len(self._clients) >= self._max_clients:
            logger.warning(
                f"Raw TCP: refusing {peer}: {len(self._clients)} clients "
                f"connected (max_clients={self._max_clients})"
            )
            writer.close()
            return
        _set_keepalive(writer.get_extra_info("socket"))
        client = _Client(writer, peer, asyncio.current_task())
        self._clients.add(client)
        logger.info(
            f"Raw TCP client connected ({peer}), {len(self._clients)} total")
        try:
            await self._serve(client, reader)
        except (ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"Raw TCP client {peer} failed")
        finally:
            self._clients.discard(client)
            writer.transport.abort()
            logger.info(
                f"Raw TCP client disconnected ({peer}), "
                f"{len(self._clients)} remaining"
            )

    async def _serve(self, client: _Client,
                     reader: asyncio.StreamReader) -> None:
        buf = bytearray()
        while True:
            chunk = await reader.read(_READ_SIZE)
            if not chunk:
                return
            buf.extend(chunk)
            want_status = False
            for packet in take_packets(buf):
                if packet == CMD_REQUEST:
                    want_status = True
                elif packet == CMD_RCU_ON:
                    if not client.rcu:
                        logger.debug(f"Raw TCP {client.peer}: RCU on")
                    client.rcu = True
                elif packet == CMD_RCU_OFF:
                    if client.rcu:
                        logger.debug(f"Raw TCP {client.peer}: RCU off")
                    client.rcu = False
                else:
                    self._forward(client, FORWARD[packet])
            if want_status and not await self._send_status(client):
                return

    async def _send_status(self, client: _Client) -> bool:
        """Answer a REQUEST from cache; stay silent while the amp is not
        alive. False when the client is gone or stopped reading."""
        frame = self._handler.last_csv_frame
        if frame is None or not self._handler.amp_alive(self._alive_threshold):
            return True
        client.writer.write(frame)
        try:
            await asyncio.wait_for(client.writer.drain(), _WRITE_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(
                f"Raw TCP client {client.peer} stopped reading; closing it")
            return False
        return True

    def _forward(self, client: _Client, name: str) -> None:
        # INFO like the WebSocket's "Command from ...": the journal is how a
        # stray OPERATE or power_off gets traced back to a client.
        if name == "power_off" and not self._allow_power_off:
            logger.warning(
                f"Raw TCP command from {client.peer}: power_off refused "
                f"(tcp.allow_power_off is off)"
            )
            return
        if (name in _TUNE_CONFLICTS and self._tune is not None
                and self._tune.is_running):
            logger.warning(
                f"Raw TCP command from {client.peer}: {name} refused "
                f"while a tune cycle is running"
            )
            return
        logger.info(f"Raw TCP command from {client.peer}: {name}")
        if name == "power_off" and self._power is not None:
            # As the WebSocket does: PowerController holds the power lock and
            # tells SerialHandler a power action is under way.
            task = asyncio.ensure_future(self._power.power_off())
            self._background.add(task)
            task.add_done_callback(self._power_done)
        else:
            self._handler.send_command(name)

    def _power_done(self, task: asyncio.Future) -> None:
        self._background.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error(f"Raw TCP power_off failed: {task.exception()!r}")
