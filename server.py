#!/usr/bin/env python3
"""SPE Amplifier Remote Control Server.

Modernized Python 3 port of the OH2GEK SPE remote control.
Communicates with SPE Expert amplifiers via serial and serves
a web-based remote control interface over WebSocket.
"""

import asyncio
import logging
import signal
import sys
from pathlib import Path

import tornado.ioloop

from spe import __version__
from spe.config import load_config
from spe.app import make_app
from spe.serial_handler import SerialHandler
from spe.power_control import PowerController
from spe.websocket_handler import AmplifierWebSocket
from spe.radio_controller import RadioController
from spe.tune_orchestrator import TuneOrchestrator
from spe.operate_guard import OperateGuard
from spe.update_check import UpdateChecker


async def presence_heartbeat_loop(
    serial_handler: SerialHandler,
    interval: float,
    amp_alive_threshold: float,
) -> None:
    """Periodically broadcast a presence heartbeat to all WebSocket clients.

    Distinct from :attr:`PollingConfig.heartbeat`, which forces a state
    re-broadcast on the existing channel. This loop emits a separate
    ``{"heartbeat": True, "serial": "up"|"down", ...}`` message at a
    short, fixed cadence regardless of whether amp serial frames are
    flowing.

    ``serial`` reports **amp liveness**, not USB-link state. The FTDI
    cable stays USB-connected to the Pi even when the amp's CPU is dead,
    so ``serial_handler.connected`` would lie. Instead, ``serial: "up"``
    iff a CSV state frame OR an RCU display frame has been parsed within
    ``amp_alive_threshold`` seconds. CSV alone is insufficient because
    the amp slows CSV emission in STANDBY below the heartbeat threshold,
    which would otherwise produce false serial:"down" → POWERED OFF
    banners on clients while the amp is fine.

    Two consequences clients depend on:

    1. They learn within ``interval + amp_alive_threshold`` seconds that
       the amp went off — the serial-down transition no longer requires
       a fresh WS connect + snapshot to see.
    2. They see *something* flowing every ``interval`` seconds, which
       prevents heartbeat-based client reconnect loops (e.g. MacExpert
       reconnecting every 5 s when no msgs arrive).

    A new client also gets this message once at connect (see
    ``AmplifierWebSocket.open``), so it never waits for the next tick.
    """
    logger = logging.getLogger("spe.heartbeat")
    while True:
        try:
            await asyncio.sleep(interval)
            alive = serial_handler.amp_alive(amp_alive_threshold)
            AmplifierWebSocket.broadcast_raw(
                AmplifierWebSocket.presence_json(alive)
            )
        except asyncio.CancelledError:
            logger.info("presence_heartbeat_loop cancelled")
            break
        except Exception:
            logger.exception("presence_heartbeat_loop error; continuing")


def main() -> None:
    # Distinguish "user passed a path" from "no arg, fall back to default":
    # if a path is given explicitly it must exist, so a typo or copy-pasted
    # placeholder fails loudly instead of silently running on defaults.
    # Bare invocation with no arg keeps the original tolerant behaviour
    # (load_config logs a warning and uses defaults if config.yaml is absent).
    if len(sys.argv) > 1:
        config_path = sys.argv[1]
        if not Path(config_path).exists():
            print(
                f"error: config file {config_path!r} not found",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        config_path = "config.yaml"
    config = load_config(config_path)

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger = logging.getLogger("spe")

    serial_handler = SerialHandler(
        serial_config=config.serial,
        polling_config=config.polling,
        on_state_update=AmplifierWebSocket.broadcast_state,
        on_rcu_frame=AmplifierWebSocket.broadcast_rcu_frame,
        temperature_unit=config.amp.temperature_unit,
    )

    power_controller = PowerController(
        serial_config=config.serial,
        serial_handler=serial_handler,
    )

    # Optional radio control for orchestrated TUNE + band sweep. The
    # RadioController drives the rig chosen by radio.kind — a FlexRadio
    # 6000 over SmartSDR ("flex") or an ExpertSDR3/SunSDR over TCI
    # ("tci") — through one generic interface. "none" disables tuning.
    #
    # On-demand lifecycle: the controller does NOT open the control
    # session at startup. It connects when a client opens its Sweep menu
    # (the radio_connect WS command) or, as a safety net, lazily at the
    # start of a tune cycle, and disconnects when the cycle is over. The
    # active kind/settings can be changed live by a client (set_radio_config)
    # without a restart. Always built so a client can switch a "none" config
    # to flex/tci at runtime; tunes simply FAIL while kind == "none".
    radio_controller = RadioController(
        config.radio, config.flex, config.tci,
        on_status=AmplifierWebSocket.broadcast_tune_event,
    )
    tune_orchestrator = TuneOrchestrator(
        serial_handler=serial_handler,
        radio_controller=radio_controller,
        on_status=AmplifierWebSocket.broadcast_tune_event,
        sweep_limits=config.sweep.effective_limits(),
        band_check=config.sweep.band_check,
    )
    if not config.sweep.band_check:
        logger.info("Tune band check off (sweep.band_check: false)")
    if config.sweep.describe():
        logger.info("Band sweep band plan: %s", config.sweep.describe())
    logger.info(
        "Radio control: kind=%s — connects on Sweep-menu open / tune start",
        config.radio.kind,
    )

    # Optional raw-TCP pass-through of the amp's own protocol (tcp: section,
    # off by default) for apps written for a directly attached amp. Answers
    # status requests from the handler's cache and forwards commands through
    # send_command, so the serial port keeps a single owner.
    tcp_passthrough = None
    if config.tcp.enabled:
        from spe.tcp_passthrough import TcpPassthroughServer
        tcp_passthrough = TcpPassthroughServer(
            serial_handler,
            host=config.tcp.host,
            port=config.tcp.port,
            max_clients=config.tcp.max_clients,
            amp_alive_threshold=config.polling.amp_alive_threshold,
            power_controller=power_controller,
            allow_power_off=config.tcp.allow_power_off,
            tune_orchestrator=tune_orchestrator,
        )
        serial_handler.add_rcu_listener(tcp_passthrough.on_rcu_frame)

    # OPERATE from a WebSocket client goes through the failsafe for a SET
    # menu left open on the amp (presses DISPLAY once, then OPERATE again).
    operate_guard = OperateGuard(
        serial_handler,
        notify=AmplifierWebSocket.broadcast_notice,
        tune_orchestrator=tune_orchestrator,
        amp_alive_threshold=config.polling.amp_alive_threshold,
    )

    AmplifierWebSocket.configure(
        serial_handler=serial_handler,
        power_controller=power_controller,
        tune_orchestrator=tune_orchestrator,
        radio_controller=radio_controller,
        app_config=config,
        config_path=config_path,
        heartbeat=config.polling.heartbeat,
        amp_alive_threshold=config.polling.amp_alive_threshold,
        operate_guard=operate_guard,
    )

    # GitHub release check: own daemon thread, first look ~60 s after
    # start then daily; the dashboard reads the cached answer from
    # /api/update. Never on the amp control path, never auto-updates.
    update_checker = UpdateChecker(enabled=config.updates.check)

    app = make_app(update_checker=update_checker)
    app.listen(config.server.port, address=config.server.host)

    logger.info(f"spe-remote {__version__}")
    logger.info(
        f"Server listening on http://{config.server.host}:{config.server.port}/"
    )
    update_checker.start()
    logger.info(f"Serial port: {config.serial.port} @ {config.serial.baudrate} baud")

    loop = asyncio.get_event_loop()

    if tcp_passthrough is not None:
        try:
            loop.run_until_complete(tcp_passthrough.start())
        except OSError as e:
            # The dashboard and every WebSocket client still work without it.
            logger.error(
                f"Raw TCP pass-through could not listen on "
                f"{config.tcp.host}:{config.tcp.port}: {e}; running without it"
            )
            tcp_passthrough = None

    # Graceful shutdown
    def shutdown(sig, frame):
        logger.info("Shutting down...")
        # Schedule serial handler stop on the asyncio loop
        try:
            loop.call_soon_threadsafe(loop.create_task, serial_handler.stop())
        except Exception:
            # Fallback: ensure a stop task is scheduled
            loop.call_soon_threadsafe(lambda: loop.create_task(serial_handler.stop()))

        # Stop Tornado IOLoop in a signal-safe way
        tornado.ioloop.IOLoop.current().add_callback_from_signal(
            tornado.ioloop.IOLoop.current().stop
        )

        # Also stop the asyncio loop after pending tasks complete
        loop.call_soon_threadsafe(loop.stop)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    # Start serial handler + presence-heartbeat as async tasks
    serial_task = loop.create_task(serial_handler.start())
    heartbeat_task = loop.create_task(
        presence_heartbeat_loop(
            serial_handler,
            config.polling.presence_heartbeat,
            config.polling.amp_alive_threshold,
        )
    )
    logger.info(
        f"Presence heartbeat every {config.polling.presence_heartbeat:.1f}s "
        f"(amp_alive_threshold={config.polling.amp_alive_threshold:.1f}s)"
    )

    # No radio connect at startup — the RadioController opens the control
    # session on demand (Sweep-menu open / tune start) and closes it when
    # the cycle is over. See the on-demand lifecycle note above.

    try:
        tornado.ioloop.IOLoop.current().start()
    finally:
        update_checker.stop()

        # Ensure background tasks are cancelled if still running
        cleanup_tasks = [serial_task, heartbeat_task]
        for task in cleanup_tasks:
            try:
                if not task.done():
                    task.cancel()
            except Exception:
                pass

        # Close the radio socket if a tune cycle left it open.
        if radio_controller is not None:
            try:
                loop.run_until_complete(radio_controller.disconnect())
            except Exception:
                logger.exception("Error while closing radio connection")

        # Close the raw-TCP clients before the serial port, so none of them
        # queues a command into a handler that is going away.
        if tcp_passthrough is not None:
            try:
                loop.run_until_complete(tcp_passthrough.stop())
            except Exception:
                logger.exception("Error while stopping raw TCP pass-through")

        # Make a best-effort to stop serial handler and close resources
        try:
            loop.run_until_complete(serial_handler.stop())
        except Exception:
            logger.exception("Error while stopping serial handler")

        logger.info("Server stopped")


if __name__ == "__main__":
    main()
