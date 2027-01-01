"""Alarm latch and trip log.

An alarm letter can be in the amp's STATUS frame for only a moment, and a
drop from OPERATE to STANDBY that nobody asked for says nothing about why.
This keeps the latest alarm as an event until a newer one replaces it, and
when the amp leaves OPERATE by itself it reads the display for a few
seconds and logs one line with what the screen said (e.g. ``CAT ERROR``,
the 2026-12-23 case where the amp stopped following the Flex's CAT).

Idea and rules from danweecc/SPE-dash (MIT), ``docs/amp-protocol.md``,
"Warnings, alarms and trips":

* A new alarm letter is logged and becomes the event at once.
* OPERATE -> STANDBY counts as a trip unless, just before it, a client
  sent OPERATE or OFF (5 s; an OPERATE that *put* the amp in OPERATE
  doesn't count, so a trip soon after OPERATE is still caught) or TUNE
  (20 s), or the TUNE LED is on, or the amp came on less than 30 s ago
  (a CAT ERROR is common while the radio link settles).
* A trip starts a capture: for ``CAPTURE_S`` the display text is kept
  (up to 4 different screens) and any alarm or warning is added. An
  alarm seen up to 3 s before the drop counts too.
* At the end the amp must still be answering; if not, it was switched
  off (its front panel passes through STANDBY) and nothing is reported.
  A TUNE LED during the capture (a tune from the front panel) cancels it.

Our change: a drop with no alarm and no message on the screen is logged
but not kept as the event, because it is most likely the front panel's
OPERATE key, which this server can't see.

Everything here runs on the asyncio loop (SerialHandler feeds it), so it
needs no locks. Times are ``time.monotonic()``; events carry wall-clock
``at`` for clients.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

from spe.protocol import AmplifierState, screen_lines, screen_message

logger = logging.getLogger(__name__)

CAPTURE_S = 3.0           # how long the screen is read after a trip
OPER_CMD_WINDOW = 5.0     # a client's OPERATE / OFF this recent explains a drop
TUNE_CMD_WINDOW = 20.0    # a TUNE this recent explains a drop
ONLINE_GRACE = 30.0       # drops this soon after the amp came on are only logged
ALARM_BEFORE = 3.0        # an alarm this long before the drop is its cause
WARNING_REPEAT = 10.0     # the same warning is not logged again within this
MAX_SCREENS = 4


class TripWatch:
    def __init__(self, wall_clock=time.time):
        self._wall = wall_clock
        self.event: Optional[dict] = None
        self._cmd_at: dict[str, float] = {}
        self._alive_since: float = 0.0
        self._prev_op = ""
        self._oper_since: float = 0.0
        self._prev_alarm = ""
        self._last_alarm: tuple[str, float] = ("", 0.0)
        self._prev_warning = ""
        self._warning_logged: dict[str, float] = {}
        self._screen: list[str] = []
        self._message = ""
        self._capture: Optional[dict] = None

    # -- inputs ---------------------------------------------------------

    def note_command(self, name: str, now: float) -> None:
        """A command went to the amp (any client, or the server itself)."""
        self._cmd_at[name] = now

    def note_alive_start(self, now: float) -> None:
        """The amp started answering (first frame, or after a silence)."""
        self._alive_since = now
        self._prev_op = ""          # a drop across an off period is no trip

    def on_screen(self, payload: bytes, tune_led: bool, now: float) -> None:
        """Every RCU display frame."""
        self._screen = screen_lines(payload)
        self._message = screen_message(payload)
        cap = self._capture
        if cap is None:
            return
        if tune_led:
            logger.info("Amp left OPERATE for a TUNE from its front panel "
                        "(TUNE LED on); not a trip")
            self._capture = None
            return
        text = " | ".join(self._screen)
        if text and text not in cap["screens"] and len(cap["screens"]) < MAX_SCREENS:
            cap["screens"].append(text)
        if self._message and not cap["message"]:
            cap["message"] = self._message

    def on_state(self, state: AmplifierState, now: float,
                 tune_led: bool) -> tuple[bool, bool]:
        """Every parsed STATUS frame. Returns ``(event_changed,
        capture_started)``; after a capture starts the caller must call
        :meth:`finish` once ``CAPTURE_S`` has passed, even if the amp
        goes silent."""
        changed = False
        started = False

        warning = state.warnings
        if warning and warning != self._prev_warning:
            if now - self._warning_logged.get(warning, -1e9) >= WARNING_REPEAT:
                logger.info("Amp warning: %s", warning)
                self._warning_logged[warning] = now
        self._prev_warning = warning
        if warning and self._capture is not None:
            if warning not in self._capture["warnings"]:
                self._capture["warnings"].append(warning)

        alarm = state.error
        if alarm and alarm != self._prev_alarm:
            logger.warning("Amp ALARM: %s%s%s", alarm,
                           f"; warning: {warning}" if warning else "",
                           f"; screen: {self._message}" if self._message else "")
            self._last_alarm = (alarm, now)
            if self._capture is not None:
                self._capture["alarm"] = alarm
            else:
                self.event = self._make_event(
                    "alarm", alarm, [warning] if warning else [],
                    self._message, [" | ".join(self._screen)] if self._screen else [])
                changed = True
        self._prev_alarm = alarm

        op = state.op_status
        if self._prev_op == "Oper" and op == "Stby":
            why = self._explained(now, tune_led)
            if why:
                logger.info("Amp OPERATE -> STANDBY: %s", why)
            elif self._capture is None:
                last_alarm, at = self._last_alarm
                self._capture = {
                    "started": now,
                    "alarm": last_alarm if last_alarm and now - at <= ALARM_BEFORE else "",
                    "warnings": [warning] if warning else [],
                    "screens": [],
                    "message": "",
                }
                started = True
        elif op == "Oper" and self._prev_op != "Oper":
            self._oper_since = now
        self._prev_op = op
        return changed, started

    def finish(self, now: float, answering: bool) -> bool:
        """End a capture that has run ``CAPTURE_S``. ``answering``: the amp
        sent a frame in the last moment. Returns True if the event changed."""
        cap = self._capture
        if cap is None or now - cap["started"] < CAPTURE_S:
            return False
        self._capture = None
        if not answering:
            logger.info("Amp went OPERATE -> STANDBY and then stopped "
                        "answering: switched off, not a trip")
            return False
        screens = "; ".join(cap["screens"]) or "(no display frames)"
        if not cap["alarm"] and not cap["message"]:
            logger.info("Amp went OPERATE -> STANDBY with no command from here, "
                        "no alarm and no message on the screen (front-panel "
                        "key?); warnings: %s; screen: %s",
                        ", ".join(cap["warnings"]) or "none", screens)
            return False
        kind = "alarm" if cap["alarm"] else "trip"
        logger.warning("Amp trip: OPERATE -> STANDBY with no command from here; "
                       "alarm: %s; warnings: %s; message: %s; screen: %s",
                       cap["alarm"] or "none", ", ".join(cap["warnings"]) or "none",
                       cap["message"] or "none", screens)
        self.event = self._make_event(kind, cap["alarm"], cap["warnings"],
                                      cap["message"], cap["screens"])
        return True

    @property
    def capturing(self) -> bool:
        return self._capture is not None

    # -- helpers --------------------------------------------------------

    def _explained(self, now: float, tune_led: bool) -> str:
        """Why a drop to STANDBY is not a trip, or "" if it may be one."""
        for name in ("oper", "power_off"):
            at = self._cmd_at.get(name)
            # Only a key sent while the amp was already in OPERATE (the
            # toggle that took it out) explains the drop.
            if at is not None and at >= self._oper_since and now - at <= OPER_CMD_WINDOW:
                return f"{'OPERATE' if name == 'oper' else 'OFF'} sent {now - at:.1f} s before"
        at = self._cmd_at.get("tune")
        if at is not None and now - at <= TUNE_CMD_WINDOW:
            return f"TUNE sent {now - at:.1f} s before"
        if tune_led:
            return "TUNE LED on"
        if now - self._alive_since < ONLINE_GRACE:
            return (f"amp came on {now - self._alive_since:.0f} s before "
                    f"(screen: {self._message or 'nothing to note'})")
        return ""

    def _make_event(self, kind: str, alarm: str, warnings: list,
                    message: str, screens: list) -> dict:
        return {
            "at": round(self._wall(), 1),
            "kind": kind,
            "alarm": alarm,
            "warnings": list(warnings),
            "message": message,
            "screen": list(screens),
        }
