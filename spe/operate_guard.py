"""OPERATE failsafe for a SET menu left open on the amp.

While a SET menu page is open the amp ignores the OPERATE key, so a
remote OPERATE click does nothing and the operator can't see why. This
watches an OPERATE sent from STANDBY:

1. Send OPERATE and wait ``WAIT_OPER`` for STATUS to show OPERATE.
2. Still STANDBY and the display shows a menu page
   (``SerialHandler.last_menu_open``, from a recent frame): press DISPLAY
   once, which leaves the menu, wait ``DISPLAY_SETTLE``, then send
   OPERATE once more and wait again.
3. Still STANDBY: tell the clients "OPERATE refused: the amp stayed in
   STANDBY".

DISPLAY is pressed only when a menu is seen, because on the home screen
it just flips the bottom line. Going to STANDBY is never checked or
retried, and nothing here runs while a tune holds the amp.

From danweecc/SPE-dash (MIT), ``docs/amp-protocol.md``, "OPERATE /
STANDBY", "Stuck-in-menu failsafe". Theirs also presses DISPLAY when no
display frame came back to check; ours doesn't (our display frames arrive
every 0.5 s, so a missing one means something else is wrong).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional

logger = logging.getLogger(__name__)

WAIT_OPER = 2.5        # s for STATUS to show OPERATE after the key
DISPLAY_SETTLE = 0.8   # s after DISPLAY before OPERATE is sent again
RCU_FRESH = 1.5        # s: a display frame older than this can't show a menu
POLL = 0.1

REFUSED = "OPERATE refused: the amp stayed in STANDBY"


class OperateGuard:
    def __init__(self, serial_handler, notify: Callable[[str, str], None],
                 tune_orchestrator=None, amp_alive_threshold: float = 3.0):
        self.serial = serial_handler
        self._notify = notify
        self._tune = tune_orchestrator
        self._alive = amp_alive_threshold
        self._task: Optional[asyncio.Task] = None

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def request(self) -> None:
        """A client pressed OPERATE. On the asyncio loop."""
        s = self.serial
        if self.busy:
            # OPERATE is a toggle: a second press while the first is being
            # checked could undo it.
            logger.info("OPERATE ignored: the last one is still being checked")
            return
        tuning = self._tune is not None and self._tune.is_running
        if (tuning or s.state.op_status != "Stby"
                or not s.amp_alive(self._alive)):
            s.send_command("oper")      # to STANDBY, or no state to check
            return
        self._task = asyncio.get_running_loop().create_task(self._operate())

    async def _operate(self) -> None:
        s = self.serial
        try:
            s.send_command("oper")
            if await self._wait_oper():
                return
            if s.last_menu_open and s.last_rcu_age <= RCU_FRESH:
                logger.warning("OPERATE ignored by the amp: a SET menu is open; "
                               "pressing DISPLAY and sending OPERATE once more")
                self._notify("OPERATE: a menu was open on the amp; pressed "
                             "DISPLAY and sent OPERATE again", "info")
                s.send_command("display")
                await asyncio.sleep(DISPLAY_SETTLE)
                if s.state.op_status == "Stby":
                    s.send_command("oper")
                if await self._wait_oper():
                    logger.info("OPERATE took after DISPLAY closed the menu")
                    return
            logger.warning("%s (op_status %s, menu %s)", REFUSED,
                           s.state.op_status,
                           "open" if s.last_menu_open else "not seen")
            self._notify(REFUSED, "warning")
        except Exception:
            logger.exception("OPERATE failsafe failed")

    async def _wait_oper(self) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WAIT_OPER
        while loop.time() < deadline:
            await asyncio.sleep(POLL)
            if self.serial.state.op_status == "Oper":
                return True
        return False
