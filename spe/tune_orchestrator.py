"""Single-frequency ATU tune orchestrator.

Coordinates the three moving parts of an SM5TOG-style tune cycle on
the SPE 1.5K-FA:

  1. SerialHandler — send the SPE TUNE keycode (CMD_TUNE = 0x09),
     read the live ``last_tune_active`` flag (byte 4 bit 6 of each
     incoming RCU frame, set CLEAR when the front-panel TUNE LED is
     lit) to detect tune entry and ATU completion.
  2. RadioConnection — set the channel's freq/mode and tune power,
     key the built-in tune carrier on / off. The backend is whichever
     rig the client selected (Flex over SmartSDR, SunSDR over TCI).
  3. status callback — relay phase transitions out to WS clients so
     MacExpert / the browser dashboard can render progress.

Phase 2a scope: a single cycle on the radio's current freq (or an
optional override). Phase 2b will wrap this in a band-sweep loop.

Design notes:

  * No blind timing: the only timeouts are *safety* timeouts (refuse
    to wait forever if the LED never lights or the ATU never finishes).
    Steady-state progress is driven by the LED bit, not the clock.
  * LED-off is not a pass: once the amp ends the tune, the result is
    judged with the carrier still on, from the amp's own CSV status
    (ATU SWR within TUNE_MAX_SWR, power present, no warning or error).
    A failed tune is tried again, up to TUNE_ATTEMPTS times in all, and
    a sweep goes on past a sub-band that still fails (2026-12-23).
  * Cleanup-first: the carrier-off command runs in a finally block so
    a crashed or cancelled orchestrator can't leave the rig in TX.
  * No interlock create dance: firmware 1.4.0.0 on the test rig
    rejected the ethernet-interlock commands, and direct
    ``transmit tune on`` was accepted without needing the dance.
    Re-evaluate when newer firmware is in play.
  * Leave the amp how we found it: tune_single/tune_band drop the amp
    to STBY themselves (CMD_OPERATE toggle, verified via CSV
    op_status) and hand OPERATE back at the end iff it was on at the
    start. The per-cycle preflight still hard-checks STBY as a safety
    net against mid-sweep front-panel flips.
  * The radio rules the band: tune_band maps the radio's current freq
    to its ham band and sweeps THAT band — a menu pick for a
    different band is overridden with a note, never refused
    (operator's call: the antenna follows the radio, so the radio's
    band is always the safe one to tune). The explicit pick is only
    used when the radio's band can't be read. Antenna selection
    itself stays with the operator — spe-remote never touches it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional

from spe.radio import RadioConnection
from spe.radio_controller import RadioController
from spe.serial_handler import SerialHandler
from spe.spe_band_table import BAND_TABLE, band_for_freq, lookup as lookup_band

logger = logging.getLogger(__name__)

# Time the amp gets to acknowledge our TUNE keycode by lighting the
# LED (byte 4 bit 6 → CLEAR). The RCU tick interval is 0.5 s, so the
# worst-case latency for the bit to update on our side is one tick;
# 2 s gives us four tick windows of slack, which is plenty.
TUNE_ENTRY_TIMEOUT = 2.0

# Max time we wait, carrier on, for the amp to end the tune itself
# (TUNE LED off). Most tunes end in 1-2 s, but on 2026-12-23 the ATU was
# still searching at 7.188 MHz when the old 10 s limit cut the carrier,
# four times in a row; 30 s is Manoj's figure. It stays bounded so a hung
# amp can't strand the carrier on the antenna. The real danger, losing
# sight of the LED, has its own faster guard: RCU_STALE_TIMEOUT.
TUNE_SWEEP_TIMEOUT = 30.0

# Cut the carrier at once if no RCU display frame (the only source of the
# TUNE LED bit) has arrived for this long while it is on. The RCU ticker
# sends a frame every 0.5 s during a tune and about every 1.5 s at worst
# in STANDBY, so 3 s is two missed frames plus margin.
RCU_STALE_TIMEOUT = 3.0

# Pass limit for the tune result: the amp's ATU SWR (CSV field 11, the
# SWR the amp itself sees after the match), read with the carrier still
# on once the LED has gone off. Manoj, 2026-12-23. Good tunes end at 1.00.
TUNE_MAX_SWR = 1.5

# After the LED goes off, keep the carrier on until a CSV status frame
# taken at least this long after LED-off has arrived, so the reading is
# the ATU's final match, not a frame from mid-search. TX polling is
# 0.2 s, so 0.4 s is two frames.
RESULT_SETTLE = 0.4
# Give up waiting for that frame after this long (then the check fails
# with "no fresh reading" rather than judging a stale one).
RESULT_TIMEOUT = 1.5

# Warnings that say nothing about the tune and must not fail it. The amp
# reports "POWER SWITCH HELD BY REMOTE" when spe-remote holds DTR/RTS.
RESULT_IGNORED_WARNINGS = frozenset({"POWER SWITCH HELD BY REMOTE"})

# Tries per tune (a sweep sub-band, or tune_single) before it counts as
# failed. Manoj, 2026-12-23: "repeat tuning max 3 times". Only tune
# failures are retried (LED never lit, ATU never finished, result failed
# the check); a fault that would fail every try (amp left STBY, radio
# link error, display frames lost) is not.
TUNE_ATTEMPTS = 3

# After a failed try the amp may still be in TUNE mode with the carrier
# gone: on 2026-12-23 it stayed in TUNE ~7 s, reported "TUNING WITH NO
# POWER" and then turned the LED off itself. Wait this long for that
# before the next try; if the LED is still on, the sweep stops.
TUNE_EXIT_TIMEOUT = 15.0

# Band check (sweep.band_check, on by default): the amp must report the
# radio's band before TUNE is pressed, and keep reporting it while the
# carrier is on. On 2026-12-23 the amp had stopped following the Flex's
# CAT and jumped between 10m and 40m during a 10m sweep. An amp that
# follows gets AMP_BAND_TIMEOUT to catch up with a fresh band change;
# CSV status polls run every 1 s when idle.
AMP_BAND_TIMEOUT = 5.0
# The same wait covers the input check: with radio.kind flex, the amp must
# be on the input its own display showed as "CAT FLEX" (SerialHandler.
# flex_input; no check until it has shown one). On the other input it
# follows the other radio, and the Flex's carrier goes to a port that
# isn't selected.
# A CSV frame older than this can't vouch for the amp's band or input.
AMP_STATE_FRESH = 3.0

# How often we poll ``serial.last_tune_active`` during the wait
# loops. RCU frames arrive at 0.5 s ticks; polling at 0.1 s means
# we observe each transition within ~100 ms of the next RCU update.
_POLL_INTERVAL = 0.1

# Time the amp gets to reflect an OPERATE↔STBY toggle (CMD_OPERATE
# keycode) in its CSV op_status. Idle CSV polling runs at ~1 s
# intervals, so 4 s covers several status frames of slack.
OPER_SWITCH_TIMEOUT = 4.0
# The amp ignores the OPERATE key while it is in TUNE. When a tune is cut
# short (carrier never keyed, or taken away) it stays there until it gives
# up: 4 to 24 s seen on the 1.5K-FA (2026-12-23). So handing OPERATE back
# waits for the TUNE LED to go off first, up to this long.
OPER_TUNE_EXIT_TIMEOUT = 40.0

# Time we allow the backend's own event stream (a Flex's post-connect
# ``sub slice all`` events, TCI's startup dump) to populate its state
# cache before the band check gives up on reading the radio's freq.
# Channel status normally arrives within tens of ms; 2 s is generous.
RADIO_STATE_TIMEOUT = 2.0

# Mode the channel is switched to for the duration of a tune. CW keys
# its carrier exactly on the dial freq; DIGU/DIGL (and RTTY) carry a
# TX offset that shifts the actual carrier, which near a band edge
# lands outside the band and makes the rig refuse to key — operator-
# observed failure mode 2026-09-02, and the operator's own workaround
# ("switch to CW and tune") is what this automates. The pre-tune mode
# is restored afterwards by the existing VFO snapshot/restore.
TUNE_MODE = "CW"


# Status phases emitted via on_status. The orchestrator always ends
# in one of SUCCESS, FAIL, or ABORT — those are the terminal states
# clients can latch on to.
PHASES = (
    "STARTED",         # cycle accepted; preflight begins
    "PREFLIGHT_OK",    # amp in STBY, carrier off, ready to send TUNE
    "STBY_SET",        # amp confirmed in STBY (auto-switched from OPERATE
                       # if needed, remembering the prior mode)
    "OPER_WAIT",       # OPERATE is owed, but the amp is still in TUNE;
                       # waiting for it to leave
    "OPER_RESTORED",   # amp handed back to OPERATE at the end (only when
                       # it was in OPERATE at the start)
    "VFO_SAVED",       # operator's freq+mode snapshotted before any change
    "MODE_SET",        # channel switched to CW for the tune (avoids the
                       # DIGU/DIGL TX offset near band edges; the saved
                       # mode comes back with VFO_RESTORED)
    "FREQ_SET",        # radio channel tuned to target freq (only if override)
    "TUNE_SENT",       # SPE TUNE keycode written
    "LED_ON",          # SPE confirmed TUNE entry (byte 4 bit 6 CLEAR)
    "CARRIER_ON",      # radio tune carrier on; ATU should now sweep
    "LED_OFF",         # SPE LED off — the amp ended the tune (not yet judged)
    "TUNE_CHECKED",    # result passed: ATU SWR within TUNE_MAX_SWR, power
                       # present, no warning/error (message has the values)
    "TUNE_FAILED",     # one try failed (message: why). Not terminal.
    "TUNE_RETRY",      # the same freq is tuned again (message:
                       # "attempt N of M" + why the last failed)
    "SUBBAND_FAILED",  # a sweep's sub-band failed every try; the sweep
                       # goes on. Not terminal.
    "CARRIER_OFF",     # radio carrier stopped
    "VFO_RESTORED",    # operator's saved freq+mode written back — only
                       # emitted when the radio actually took it; a
                       # failed restore is a FAIL instead
    "SUCCESS",         # terminal: single cycle completed cleanly
    "FAIL",            # terminal: error during the cycle (message has why)
    "ABORT",           # terminal: external stop() while running
    # Band-sweep phases — emitted in addition to the per-cycle phases
    # above when tune_band() is running.
    "BAND_CHECKED",    # sweep band resolved from the radio's current freq
                       # (radio rules; the explicit pick is used only when
                       # the radio's band can't be read)
    "SWEEP_STARTED",   # band sweep accepted; first sub-band about to start
    "SWEEP_STEP",      # next sub-band's tune cycle is about to begin
    "SWEEP_DONE",      # terminal: all sub-bands tuned cleanly (a sweep in
                       # which any sub-band failed ends in FAIL instead,
                       # naming the failed ones; the sweep still visits
                       # every sub-band)
    # Radio connection-lifecycle phases — emitted by RadioController on the
    # same channel as the connection is opened on Sweep-menu open / tune
    # start and closed when the cycle is over. Listed here so clients have
    # the full phase vocabulary in one place.
    "RADIO_CONNECTING",
    "RADIO_CONNECTED",
    "RADIO_DISCONNECTED",
    "RADIO_ERROR",
    "RADIO_CONFIG_UPDATED",   # a client's set_radio_config was applied
                              # (emitted by the WS handler, not here)
)


class _CarrierFault(Exception):
    """Something that means the carrier must be off, now: the amp's RCU
    display frames stopped, or the amp isn't on the radio's band."""


StatusCallback = Callable[[str, str], None]


class TuneOrchestrator:
    """Drives one ATU tune cycle end-to-end.

    Instances are reusable — call ``tune_single()`` repeatedly. The
    orchestrator guards against concurrent cycles internally (a second
    call while one is running emits FAIL "Tune already in progress").
    """

    def __init__(
        self,
        serial_handler: SerialHandler,
        radio_controller: RadioController,
        on_status: Optional[StatusCallback] = None,
        sweep_limits: Optional[dict] = None,
        band_check: bool = True,
    ):
        self.serial = serial_handler
        # Per-band (low_khz, high_khz) from config.yaml's sweep.limits_khz:
        # a band sweep only visits sub-band centres inside its range.
        self.sweep_limits = dict(sweep_limits or {})
        # False = never compare the amp's band with the radio's
        # (sweep.band_check). For an amp with no CAT link, which only
        # changes band once it sees the carrier.
        self.band_check = band_check
        # Band the amp must be on during the current cycle; None = the
        # check is off, or the radio's freq is unknown or outside every
        # ham band.
        self._expect_band: Optional[str] = None
        # Input the amp was on when the cycle started; it must not change
        # while the carrier is on.
        self._expect_input: Optional[str] = None
        # The connection is opened on demand via the controller (see
        # _acquire_radio / _release_radio), not held for the server's life.
        # The controller also knows the active backend, channel, and power.
        self.radio_controller = radio_controller
        self.on_status = on_status

        self._running = False
        self._stop_requested = asyncio.Event()
        # Why the last _run_one_cycle failed, and whether retrying (or
        # going on to the next sub-band) is pointless because the fault
        # would fail every try. Set by _cycle_fail.
        self._fail_reason = ""
        self._fail_fatal = False
        # The run's closing FAIL message, if a tune failed. Held back and
        # emitted once, last (_finish): clients take FAIL as the end of
        # the run (they disable Stop), and the VFO_RESTORED /
        # OPER_RESTORED lines would overwrite an earlier one on screen.
        self._final_fail = ""
        self._cleanup_problems: list = []

    async def _acquire_radio(self) -> Optional[RadioConnection]:
        """Open (or reuse) the radio connection for a tune cycle.

        Returns the live connection, or None if it couldn't be
        established — in which case RadioController has already emitted a
        RADIO_ERROR status, and the caller should emit FAIL and bail."""
        return await self.radio_controller.connect()

    async def _release_radio(self) -> None:
        """Drop the radio connection now the cycle is over. Best effort."""
        await self.radio_controller.disconnect()

    def _status(self, phase: str, message: str = "") -> None:
        """Emit a phase transition. Internal logging at INFO; the
        external callback gets phase + a human-readable message."""
        logger.info(f"Tune[{phase}] {message}".rstrip())
        cb = self.on_status
        if cb is not None:
            try:
                cb(phase, message)
            except Exception:
                logger.exception("Tune on_status callback raised")

    async def tune_single(self, freq_mhz: Optional[float] = None) -> bool:
        """Run a single tune cycle. Returns True on SUCCESS, else False.

        ``freq_mhz`` overrides the radio's frequency before keying;
        omit it to tune at whatever freq the rig is already on. The
        operator's pre-call freq + mode are snapshotted and restored
        after the cycle either way — the channel is switched to CW for
        the tune (see ``TUNE_MODE``), so there is always something to
        put back.

        The amp is auto-switched to STBY for the cycle and handed back
        to OPERATE at the end iff it was in OPERATE at the start.
        """
        if self._running:
            self._status("FAIL", "Tune already in progress")
            return False

        self._running = True
        self._stop_requested.clear()
        self._final_fail = ""
        self._cleanup_problems = []
        was_operate = False
        try:
            radio = await self._acquire_radio()
            if radio is None:
                self._status("FAIL", "Radio not reachable")
                return False
            # Snapshot unconditionally — even a current-freq tune now
            # touches the channel (mode → CW), so there is always
            # something to restore.
            snap = self._snapshot(radio)
            try:
                if not await self._set_tune_mode(radio, snap):
                    return False
                stby = await self._ensure_stby()
                if stby is None:
                    return False
                was_operate = stby
                ok = await self._tune_with_retries(radio, freq_mhz)
                if not ok and not self._stop_requested.is_set():
                    self._final_fail = self._fail_reason
                return ok
            finally:
                if snap is not None:
                    await self._restore(radio, snap)
        except asyncio.CancelledError:
            # stop() while waiting for the STBY switch — _run_one_cycle
            # catches its own cancellations, so this only fires outside
            # it. The finally below still restores OPERATE if owed.
            self._status("ABORT", "cancelled")
            return False
        finally:
            if was_operate:
                await self._restore_operate()
            # Disconnect once the cycle is over, per the on-demand
            # lifecycle — the radio is only held while actually tuning.
            await self._release_radio()
            self._finish()

    async def tune_band(self, band: str = "") -> bool:
        """Sweep the SPE manual's recommended sub-band central frequencies
        for ``band`` (e.g. "20m", "40m"). For each sub-band, sets the
        Flex slice freq + runs a full tune cycle.

        **The radio rules the band**: the operator slice's freq is
        mapped to its ham band and that band is swept — ``band`` is
        overridden with a note if it disagrees, and only trusted when
        the radio's band can't be read ("" / "auto" / "current" with
        an unreadable radio FAILs). The amp is auto-switched to STBY
        for the sweep and handed back to OPERATE at the end iff it
        was in OPERATE at the start. Antenna selection stays with the
        operator — spe-remote never touches it.

        Each sub-band is tried up to ``TUNE_ATTEMPTS`` times. A sub-band
        that still fails is noted and the sweep goes on to the next one
        (Manoj, 2026-12-23). The sweep stops early only on stop() or on a
        fault that would fail every sub-band (amp left STBY, radio link
        error, carrier-off failed, display frames lost, amp stuck in
        TUNE, amp not on the radio's input or band).

        Returns True on SWEEP_DONE (every sub-band passed). False if any
        sub-band failed (the sweep then ends in FAIL naming them) or the
        sweep was stopped.
        """
        if self._running:
            self._status("FAIL", "Tune already in progress")
            return False

        self._running = True
        self._stop_requested.clear()
        self._final_fail = ""
        self._cleanup_problems = []
        radio = None
        snap = None
        was_operate = False
        try:
            radio = await self._acquire_radio()
            if radio is None:
                self._status("FAIL", "Radio not reachable")
                return False

            band = await self._resolve_sweep_band(radio, band)
            if band is None:
                return False

            # Band name is validated by _resolve_sweep_band, so these
            # lookups can't raise.
            centers_khz = lookup_band(band)
            raw_total = len(lookup_band(band, in_band_only=False))
            out_of_band = raw_total - len(centers_khz)
            limit = self.sweep_limits.get(band)
            if limit is not None:
                in_band = len(centers_khz)
                centers_khz = [f for f in centers_khz
                               if limit[0] <= f <= limit[1]]
                out_of_limit = in_band - len(centers_khz)
            if not centers_khz:
                why = ("inside the sweep limit "
                       f"{limit[0]}-{limit[1]} kHz" if limit else "in-band")
                self._status("FAIL", f"{band}: no sub-bands {why} to sweep")
                return False

            snap = self._snapshot(radio)

            if not await self._set_tune_mode(radio, snap):
                return False

            stby = await self._ensure_stby()
            if stby is None:
                return False
            was_operate = stby

            total = len(centers_khz)
            notes = []
            if limit is not None and out_of_limit > 0:
                notes.append(f"limited to {limit[0]}-{limit[1]} kHz, "
                             f"{out_of_limit} outside skipped")
            if out_of_band > 0:
                notes.append(f"{out_of_band} out-of-band entries from the "
                             "manual skipped")
            note = f" ({'; '.join(notes)})" if notes else ""
            self._status(
                "SWEEP_STARTED",
                f"{band}: {total} sub-bands "
                f"({centers_khz[0]/1000:.3f}–{centers_khz[-1]/1000:.3f} MHz)"
                + note
            )

            completed = 0
            failed = []     # (freq_mhz, reason) per sub-band that failed
            for i, center_khz in enumerate(centers_khz, start=1):
                if self._stop_requested.is_set():
                    self._status("ABORT",
                                 f"stopped at sub-band {i}/{total}")
                    return False

                freq_mhz = center_khz / 1000.0
                self._status("SWEEP_STEP",
                             f"{i}/{total}: {freq_mhz:.4f} MHz")

                ok = await self._tune_with_retries(radio, freq_mhz)
                if ok:
                    completed += 1
                elif self._stop_requested.is_set():
                    self._status("ABORT",
                                 f"stopped at sub-band {i}/{total}")
                    return False
                elif self._fail_fatal:
                    # Every further sub-band would fail the same way.
                    self._final_fail = (
                        f"sub-band {i}/{total} at {freq_mhz:.4f} "
                        f"MHz: {self._fail_reason}; sweep stopped "
                        f"({completed}/{total} tuned)")
                    return False
                else:
                    failed.append((freq_mhz, self._fail_reason))
                    self._status("SUBBAND_FAILED",
                                 f"{i}/{total}: {freq_mhz:.4f} MHz after "
                                 f"{TUNE_ATTEMPTS} tries: "
                                 f"{self._fail_reason}")

                # Brief pause between cycles — SM5TOG's PAUSE_STEP.
                # Long enough for ATU relays to settle and serial
                # buffer to drain before the next freq command.
                if i < total:
                    await asyncio.sleep(1.0)

            if failed:
                which = "; ".join(f"{f:.4f} MHz ({why})" for f, why in failed)
                self._final_fail = (
                    f"{band} sweep finished: {completed}/{total} "
                    f"sub-bands tuned; failed: {which}")
                return False
            self._status("SWEEP_DONE",
                         f"{completed}/{total} sub-bands tuned on {band}")
            return True

        except asyncio.CancelledError:
            # stop() during band check / STBY switch — the per-cycle
            # code catches its own cancellations, so this only fires
            # outside _run_one_cycle. The finally below still restores
            # the VFO and OPERATE if owed.
            self._status("ABORT", "cancelled")
            return False
        finally:
            # Restore the operator's pre-sweep VFO + mode before we
            # release _running. Best effort — log on failure but don't
            # mask whatever terminal phase the sweep produced.
            if radio is not None and snap is not None:
                await self._restore(radio, snap)
            # Hand the amp back to OPERATE last, after the carrier is
            # guaranteed off (per-cycle finally) and the VFO is back.
            if was_operate:
                await self._restore_operate()
            # Disconnect now the sweep is over (on-demand lifecycle).
            await self._release_radio()
            self._finish()

    async def _tune_with_retries(self, radio: RadioConnection,
                                 freq_mhz: Optional[float]) -> bool:
        """Run up to ``TUNE_ATTEMPTS`` tune cycles on one freq; True as
        soon as one passes. Between tries, wait for the amp to leave TUNE
        mode by itself. A fatal failure, a stop(), or an amp stuck in
        TUNE ends the tries at once. On False, ``_fail_reason`` and
        ``_fail_fatal`` say why."""
        for attempt in range(1, TUNE_ATTEMPTS + 1):
            if attempt > 1:
                self._status("TUNE_RETRY",
                             f"attempt {attempt} of {TUNE_ATTEMPTS} "
                             f"(last: {self._fail_reason})")
            ok = await self._run_one_cycle(radio, freq_mhz)
            # Fatal first: a carrier that wouldn't switch off after a good
            # tune must stop the run, not count as a pass.
            if self._fail_fatal:
                return False
            if ok:
                return True
            if self._stop_requested.is_set():
                return False
            if not await self._wait_tune_exit():
                return False
            if attempt < TUNE_ATTEMPTS:
                await asyncio.sleep(1.0)
                if self._stop_requested.is_set():
                    # Checked here because the next cycle would press TUNE
                    # on the amp before its first look at the stop flag.
                    self._status("ABORT", "stopped between tries")
                    return False
        return False

    async def _wait_tune_exit(self) -> bool:
        """After a failed try, wait for the amp to leave TUNE mode (LED
        off) by itself. False if stop() came, or (fatal) if the LED is
        still on after ``TUNE_EXIT_TIMEOUT``: the next preflight would
        refuse anyway. The carrier is already off here, so the timeout is
        enough; no display-frame guard."""
        try:
            off = await self._wait_for_tune_active(False, TUNE_EXIT_TIMEOUT)
        except asyncio.CancelledError:
            self._status("ABORT", "stopped between tries")
            return False
        if not off:
            return self._cycle_fail(
                f"{self._fail_reason}; amp still in TUNE mode "
                f"{TUNE_EXIT_TIMEOUT:.0f} s later", fatal=True)
        return True

    def _cycle_fail(self, reason: str, fatal: bool = False) -> bool:
        """Emit TUNE_FAILED for this try and remember why. ``fatal`` marks
        a fault that would fail every retry and every further sub-band.
        The run's one terminal FAIL comes from ``_finish``.
        Returns False so callers can ``return self._cycle_fail(...)``."""
        self._fail_reason = reason
        self._fail_fatal = fatal
        self._status("TUNE_FAILED", reason)
        return False

    def _cleanup_fail(self, problem: str) -> None:
        """Something couldn't be put back. After a failed tune it goes
        into the closing FAIL (``_finish``), so there is only one;
        otherwise it is reported now."""
        self._cleanup_problems.append(problem)
        if not self._final_fail:
            self._status("FAIL", problem)

    def _finish(self) -> None:
        """End of a run, after everything is restored: release _running
        and, if a tune failed, emit the closing FAIL."""
        self._running = False
        if self._final_fail:
            self._status("FAIL", "; ".join([self._final_fail,
                                            *self._cleanup_problems]))

    async def _run_one_cycle(self, radio: RadioConnection,
                             freq_mhz: Optional[float]) -> bool:
        """Single ATU tune cycle. Used by both tune_single and tune_band,
        through ``_tune_with_retries``. Caller is responsible for setting
        / clearing self._running around this method.

        Waits for the amp to end the tune itself (TUNE LED off), then
        judges the result with the carrier still on (``_check_result``):
        LED-off alone is not a pass.

        Drives the active radio through the generic RadioConnection
        interface, so the same sequence works for a Flex (SmartSDR) or a
        SunSDR (TCI) rig.
        """
        channel = self.radio_controller.channel
        power = self.radio_controller.tune_power_watts
        carrier_on = False
        success = False
        self._fail_reason = ""
        self._fail_fatal = False

        try:
            # ----- Preflight ----------------------------------------
            self._status("STARTED",
                         f"freq={freq_mhz}" if freq_mhz else "(current freq)")

            if self.serial.state.op_status != "Stby":
                return self._cycle_fail(
                    "SPE must be in STBY to tune (currently "
                    f"{self.serial.state.op_status!r})", fatal=True)

            if self.serial.last_tune_active:
                # Someone else already pressed TUNE on the front panel
                # — refuse to overlap. The cycle would still likely
                # work but the abort semantics get confusing.
                return self._cycle_fail(
                    "SPE TUNE LED already on; refusing to stack a second "
                    "cycle on top", fatal=True)

            self._status("PREFLIGHT_OK")

            # ----- Freq + mode + power setup ------------------------
            try:
                if freq_mhz is not None:
                    await radio.set_frequency(channel, freq_mhz)
                    self._status("FREQ_SET",
                                 f"channel {channel} → {freq_mhz:.6f} MHz")
                # No set_mode here: _set_tune_mode() already put the
                # channel in CW once, before the sweep loop — repeating
                # it per sub-band cost a round-trip each (18 on a full
                # sweep) and defeated its already-CW short-circuit. It
                # also set a mode _restore couldn't put back in the one
                # case _set_tune_mode deliberately skips (pre-tune mode
                # unknown, so nothing to restore).
                await radio.set_tune_power(power)
            except Exception as e:
                return self._cycle_fail(f"radio setup: {e}", fatal=True)

            # ----- The amp must be on the radio's input and band ----
            problem = await self._wait_for_amp_on_radio(radio, freq_mhz)
            if problem:
                return self._cycle_fail(problem, fatal=True)

            # ----- No TUNE on a SET menu page ----------------------
            # On a menu page the amp's keys do other things: on MANUAL
            # TUNE, TUNE while transmitting saves L/C to the sub-band
            # (danweecc/SPE-dash). getattr: test fakes may lack it.
            if (getattr(self.serial, "last_menu_open", False)
                    and self.serial.last_rcu_age <= RCU_STALE_TIMEOUT):
                return self._cycle_fail(
                    "a SET menu is open on the amp; close it (DISPLAY) "
                    "and start again", fatal=True)

            # ----- Send TUNE keycode, wait for LED ------------------
            self.serial.send_command("tune")
            self._status("TUNE_SENT", f"waiting up to {TUNE_ENTRY_TIMEOUT}s "
                         "for SPE TUNE LED")

            if not await self._wait_for_tune_active(True, TUNE_ENTRY_TIMEOUT):
                return self._cycle_fail("SPE didn't enter TUNE mode within "
                                        f"{TUNE_ENTRY_TIMEOUT}s")

            self._status("LED_ON")

            # ----- Carrier on, wait for the amp to end the tune -----
            self._guard_carrier()       # last look before keying
            try:
                await radio.tune_carrier(on=True)
            except Exception as e:
                return self._cycle_fail(f"tune_carrier(on): {e}", fatal=True)
            carrier_on = True
            self._status("CARRIER_ON",
                         f"{self.radio_controller.kind} carrier"
                         + (f" {power}W" if power else ""))

            if not await self._wait_for_tune_active(
                    False, TUNE_SWEEP_TIMEOUT, guard=True):
                return self._cycle_fail(
                    f"ATU didn't finish within {TUNE_SWEEP_TIMEOUT:.0f} s")

            self._status("LED_OFF", "amp ended the tune; checking result")

            # ----- Judge the result, carrier still on ---------------
            verdict = await self._check_result()
            if verdict is not None:
                return self._cycle_fail(verdict)

            success = True
            return True

        except _CarrierFault as e:
            return self._cycle_fail(
                f"{e}" + ("; carrier cut" if carrier_on else ""), fatal=True)
        except asyncio.CancelledError:
            self._status("ABORT", "cancelled")
            return False
        except Exception as e:
            logger.exception("Tune orchestrator crashed")
            return self._cycle_fail(f"internal error: {e}", fatal=True)
        finally:
            # Carrier off MUST run regardless of how we got here —
            # the carrier is the only thing that can hurt antennas /
            # the amp if left on. Tolerate the off failing (best
            # effort); the radio's own watchdog will cut TX eventually
            # if all else fails.
            if carrier_on:
                try:
                    await radio.tune_carrier(on=False)
                    self._status("CARRIER_OFF")
                except Exception:
                    logger.exception("Failed to stop carrier in cleanup")
                    success = False
                    self._cycle_fail("carrier-off failed in cleanup",
                                     fatal=True)

            if success:
                self._status("SUCCESS", "cycle complete")

    async def _check_result(self) -> Optional[str]:
        """Judge a tune the amp has just ended, carrier still on. Waits
        for a CSV status frame taken at least ``RESULT_SETTLE`` after
        LED-off (up to ``RESULT_TIMEOUT``), then checks it. Returns None
        on a pass (and emits TUNE_CHECKED), else the reason it failed.

        Pass = the amp reads power, reports no error and no warning
        (bar ``RESULT_IGNORED_WARNINGS``), and its ATU SWR is at most
        ``TUNE_MAX_SWR``."""
        loop = asyncio.get_event_loop()
        led_off_at = loop.time()
        deadline = led_off_at + RESULT_TIMEOUT
        fresh = False
        while loop.time() < deadline:
            if self._stop_requested.is_set():
                raise asyncio.CancelledError()
            self._guard_carrier()
            # Time the latest CSV frame arrived, on the same clock.
            frame_at = loop.time() - self.serial.last_state_age
            if frame_at >= led_off_at + RESULT_SETTLE:
                fresh = True
                break
            await asyncio.sleep(_POLL_INTERVAL)
        if not fresh:
            return (f"no fresh status reading within {RESULT_TIMEOUT} s "
                    "of the tune ending")

        st = self.serial.state
        if st.error:
            return f"amp error: {st.error}"
        if st.warnings and st.warnings not in RESULT_IGNORED_WARNINGS:
            return f"amp warning: {st.warnings}"
        try:
            watts = float(st.p_out)
        except (TypeError, ValueError):
            watts = 0.0
        if watts <= 0:
            return "amp reads no power at the end of the tune"
        try:
            swr = float(st.swr)
        except (TypeError, ValueError):
            return f"unreadable ATU SWR {st.swr!r}"
        ant = (st.aswr or "").strip()
        detail = (f"ATU SWR {swr:.2f}"
                  + (f" (antenna {ant})" if ant else "")
                  + f", {watts:.0f} W")
        if swr <= 0:
            return f"{detail}: no SWR reading"
        if swr > TUNE_MAX_SWR:
            return f"{detail}: over the {TUNE_MAX_SWR} limit"
        self._status("TUNE_CHECKED", f"{detail}, within {TUNE_MAX_SWR}")
        return None

    def _snapshot(self, radio: RadioConnection) -> Optional[dict]:
        """Capture the operator's current freq+mode via the radio backend
        so it can be restored after the cycle. Returns an opaque dict for
        :meth:`_restore`, or None if the backend doesn't know the state
        yet (restore is then skipped). Emits ``VFO_SAVED``."""
        channel = self.radio_controller.channel
        snap = radio.snapshot(channel)
        if snap is None:
            self._status("VFO_SAVED",
                         f"channel {channel} state unknown — restore disabled")
            return None
        self._status("VFO_SAVED",
                     f"channel {channel}: {snap.get('freq')} {snap.get('mode')}")
        return snap

    async def _restore(self, radio: RadioConnection,
                       snap: Optional[dict]) -> None:
        """Write a :meth:`_snapshot` result back via the radio backend.
        Best effort — never re-raises (the cycle already has its own
        terminal phase queued)."""
        if snap is None:
            return
        try:
            await radio.restore(snap)
            self._status("VFO_RESTORED",
                         f"channel {snap.get('channel')}: "
                         f"{snap.get('freq')} {snap.get('mode')}")
        except Exception as e:
            logger.exception("Failed to restore radio freq+mode")
            self._cleanup_fail(f"VFO restore: {e}")

    async def _resolve_sweep_band(self, radio: RadioConnection,
                                  requested: str) -> Optional[str]:
        """Pick the band to sweep — **the radio rules** (operator's
        design call, 2026-09-02, superseding the first-cut
        mismatch-FAIL behaviour): whenever the operator slice's freq
        maps to a ham band, that band is swept, and a menu pick for a
        different band is overridden with a note rather than refused.
        The antenna hanging off the amp is the one selected for the
        radio's band, so following the radio is always the safe
        choice — and the operator never has to fix a stale menu pick
        before tuning.

        The explicit ``requested`` band only matters when the radio's
        band can't be determined (no slice data, or freq outside every
        ham band): then it is trusted with a note. "" / "auto" /
        "current" with an unreadable radio FAILs (nothing to sweep).

        Returns the band name to sweep, or None after emitting FAIL."""
        radio_freq = await self._wait_for_radio_freq(radio)
        radio_band = (band_for_freq(radio_freq)
                      if radio_freq is not None else None)
        amp_band = self.serial.state.band
        req = requested.strip().lower()

        if radio_band is not None:
            note = ""
            key = req if req in BAND_TABLE else req + "m"
            if req not in ("", "auto", "current") and key != radio_band:
                note = f" — overriding the requested {requested.strip()}"
            if amp_band in BAND_TABLE and amp_band != radio_band:
                # Only a note here: _wait_for_amp_on_radio gives the amp time
                # to follow and refuses to key if it doesn't.
                note += (f" (amp currently shows {amp_band}; "
                         + ("it must follow before anything is keyed)"
                            if self.band_check else
                            "band check off: it follows the exciter freq "
                            "once TUNE starts)"))
            self._status("BAND_CHECKED",
                         f"radio rules: on {radio_band} "
                         f"({radio_freq:.4f} MHz) — sweeping {radio_band}"
                         + note)
            return radio_band

        # Radio band unknown — fall back to the explicit request.
        channel = self.radio_controller.channel
        why = (f"channel {channel} at {radio_freq:.4f} MHz "
               "is outside every ham band"
               if radio_freq is not None else
               f"channel {channel} state not available")
        if req in ("", "auto", "current"):
            self._status("FAIL",
                         f"can't derive the band to sweep — {why}; "
                         "pass an explicit band instead")
            return None
        # Normalize the same way lookup() does ("20" → "20m").
        key = req if req in BAND_TABLE else req + "m"
        if key not in BAND_TABLE:
            self._status("FAIL", f"Unknown band {requested!r}; "
                         f"known: {sorted(BAND_TABLE)}")
            return None
        self._status("BAND_CHECKED",
                     f"radio band unknown ({why}) — "
                     f"trusting the requested {key}")
        return key

    async def _set_tune_mode(self, radio: RadioConnection,
                             snap: Optional[dict]) -> bool:
        """Switch the channel to ``TUNE_MODE`` (CW) for the tune so the
        carrier lands exactly on the dial freq — DIGU/DIGL's TX offset
        otherwise shifts it, and near a band edge that puts the
        carrier out of band, where the rig refuses to key. Only done
        when the pre-tune mode is known (``snap``), since that's what
        guarantees ``_restore`` can put it back. Returns False after
        emitting FAIL on a protocol error.

        The generic ``TUNE_MODE`` ("CW") goes through the backend,
        which maps it to whatever its protocol wants (Flex: CWU)."""
        mode = (snap or {}).get("mode")
        channel = self.radio_controller.channel
        if mode is None:
            self._status("MODE_SET",
                         "radio mode unknown — leaving it untouched")
            return True
        # Backends report their native sub-mode (a Flex says "CWU"), so
        # match the family rather than the exact generic name.
        if str(mode).upper().startswith(TUNE_MODE):
            return True  # already CW; nothing to change
        try:
            await radio.set_mode(channel, TUNE_MODE)
        except Exception as e:
            self._status("FAIL", f"set_mode({TUNE_MODE}): {e}")
            return False
        self._status("MODE_SET",
                     f"channel {channel} → {TUNE_MODE} for the "
                     f"tune (was {mode}, restored after — DIGU/DIGL TX "
                     "offset would shift the carrier past a band edge)")
        return True

    async def _wait_for_radio_freq(self, radio: RadioConnection
                                   ) -> Optional[float]:
        """Return the operator channel's current freq (MHz), waiting up
        to RADIO_STATE_TIMEOUT for the backend's own event stream to
        populate its state cache (a Flex's post-connect ``sub slice
        all`` events, TCI's startup dump). None if it never shows up
        (or doesn't parse) — callers treat that as 'radio band
        unknown'."""
        channel = self.radio_controller.channel
        loop = asyncio.get_event_loop()
        deadline = loop.time() + RADIO_STATE_TIMEOUT
        while loop.time() < deadline:
            if self._stop_requested.is_set():
                return None
            snap = radio.snapshot(channel)
            freq = snap.get("freq") if snap else None
            if freq is not None:
                try:
                    return float(freq)
                except (TypeError, ValueError):
                    return None
            await asyncio.sleep(_POLL_INTERVAL)
        return None

    async def _ensure_stby(self) -> Optional[bool]:
        """Put the amp in STBY before tuning, remembering whether it
        was in OPERATE so the caller can hand OPERATE back afterwards.

        Returns True if the amp was in OPERATE and we toggled it to
        STBY, False if it was already in STBY (nothing to restore
        later), or None if the toggle didn't take (FAIL emitted —
        caller should bail).

        CMD_OPERATE is a *toggle*, not an absolute set, so the result
        is verified from the CSV op_status rather than assumed."""
        if self.serial.state.op_status != "Oper":
            self._status("STBY_SET", "amp already in STBY")
            return False
        self.serial.send_command("oper")
        if not await self._wait_for_op_status("Stby", OPER_SWITCH_TIMEOUT):
            self._status("FAIL",
                         "amp didn't drop to STBY within "
                         f"{OPER_SWITCH_TIMEOUT}s of the OPERATE toggle "
                         f"(still {self.serial.state.op_status!r})")
            return None
        self._status("STBY_SET", "amp switched OPERATE → STBY "
                     "(OPERATE will be restored when the tune is done)")
        return True

    async def _wait_out_tune(self) -> None:
        """Wait, before the OPERATE key, for the TUNE LED to go off. Runs
        in cleanup, so it ignores the stop flag. Gives up (and lets the
        key be tried anyway) after ``OPER_TUNE_EXIT_TIMEOUT``, or when
        the display frames stop: the LED can't be seen then."""
        if not self.serial.last_tune_active:
            return
        self._status("OPER_WAIT", "amp still in TUNE; OPERATE goes back on "
                                  "when it leaves TUNE")
        loop = asyncio.get_event_loop()
        deadline = loop.time() + OPER_TUNE_EXIT_TIMEOUT
        while (self.serial.last_tune_active and loop.time() < deadline
               and self.serial.last_rcu_age <= RCU_STALE_TIMEOUT):
            await asyncio.sleep(_POLL_INTERVAL)

    async def _restore_operate(self) -> None:
        """Hand the amp back to OPERATE after a tune that auto-switched
        it to STBY. Cleanup-path best effort: never raises; emits
        OPER_RESTORED on success, FAIL if the amp won't switch back.
        The key is a toggle, so it is sent once, and only after the amp
        has left TUNE (it ignores the key before that)."""
        try:
            await self._wait_out_tune()
            if self.serial.state.op_status == "Oper":
                # Operator (or front panel) already put it back.
                self._status("OPER_RESTORED", "amp already back in OPERATE")
                return
            self.serial.send_command("oper")
            if await self._wait_for_op_status("Oper", OPER_SWITCH_TIMEOUT,
                                              ignore_stop=True):
                self._status("OPER_RESTORED",
                             "amp restored STBY → OPERATE")
            else:
                problem = ("couldn't restore OPERATE — amp still "
                           f"{self.serial.state.op_status!r} after "
                           f"{OPER_SWITCH_TIMEOUT}s; check the front panel")
                self._cleanup_fail(problem)
        except Exception as e:
            logger.exception("Failed to restore OPERATE")
            self._cleanup_fail(f"OPERATE restore: {e}")

    async def _wait_for_op_status(self, expected: str, timeout: float,
                                  ignore_stop: bool = False) -> bool:
        """Poll ``serial.state.op_status`` until it equals ``expected``
        or ``timeout`` elapses. Returns True on match. Raises
        asyncio.CancelledError if stop() was requested, unless
        ``ignore_stop`` — the OPERATE-restore path runs in cleanup,
        where the stop flag is often still set from the abort that got
        us there."""
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if not ignore_stop and self._stop_requested.is_set():
                raise asyncio.CancelledError()
            if self.serial.state.op_status == expected:
                return True
            await asyncio.sleep(_POLL_INTERVAL)
        return False

    def _guard_carrier(self) -> None:
        """Raise ``_CarrierFault`` if the carrier must not be on:

        * no RCU display frame for ``RCU_STALE_TIMEOUT``. The TUNE LED
          bit is then frozen, so waiting out the full timeout would only
          leave the carrier on blind;
        * the amp has left the radio's band (``_expect_band``) or
          changed input (``_expect_input``)."""
        age = self.serial.last_rcu_age
        if age > RCU_STALE_TIMEOUT:
            raise _CarrierFault(
                "no display frame from the amp "
                + ("yet" if age == float("inf") else f"for {age:.1f} s")
                + ", so the TUNE LED can't be seen")
        port = self.serial.state.input
        if self._expect_input is not None and port != self._expect_input:
            raise _CarrierFault(f"amp switched from input {self._expect_input} "
                                f"to input {port} during the tune")
        band = self.serial.state.band
        if self._expect_band is not None and band != self._expect_band:
            raise _CarrierFault(f"amp changed to {band} during the tune, "
                                f"radio on {self._expect_band}")

    def _flex_input(self) -> Optional[str]:
        """The amp input the Flex is on, as the amp's display showed it.
        None when it hasn't, or another kind of radio does the tuning."""
        if self.radio_controller.kind != "flex":
            return None
        return self.serial.flex_input

    async def _wait_for_amp_on_radio(self, radio: RadioConnection,
                                     freq_mhz: Optional[float]) -> str:
        """Wait up to ``AMP_BAND_TIMEOUT`` for the amp to be on the
        radio's input and to report the radio's band, and remember both
        for ``_guard_carrier``. Returns "" when it is (or there is nothing
        to compare), else why not. Nothing has been keyed at this point."""
        self._expect_band = self._expect_input = None
        want = None
        if self.band_check:
            freq = freq_mhz
            if freq is None:
                freq = await self._wait_for_radio_freq(radio)
            want = band_for_freq(freq) if freq is not None else None
        state = self.serial.state
        loop = asyncio.get_event_loop()
        deadline = loop.time() + AMP_BAND_TIMEOUT
        while True:
            if self._stop_requested.is_set():
                raise asyncio.CancelledError()
            # Read every pass: the display can show the Flex on another
            # input at any time.
            flex_on = self._flex_input()
            fresh = self.serial.last_state_age <= AMP_STATE_FRESH
            input_ok = flex_on is None or state.input == flex_on
            band_ok = want is None or state.band == want
            nothing_to_compare = flex_on is None and want is None
            if nothing_to_compare or (fresh and input_ok and band_ok):
                self._expect_band = want
                self._expect_input = state.input if fresh else None
                return ""
            if loop.time() >= deadline:
                break
            await asyncio.sleep(_POLL_INTERVAL)
        if not fresh:
            return ("no fresh status from the amp, so its band and input "
                    "are unknown; nothing keyed")
        if not input_ok:
            return (f"amp is on input {state.input}, the Flex is on input "
                    f"{flex_on}; nothing keyed. Switch the amp to input "
                    f"{flex_on}")
        return (f"amp is on {state.band}, radio on {want} "
                f"({freq:.4f} MHz); nothing keyed. Check the amp's input "
                "and CAT link, or power-cycle the amp (no CAT link: set "
                "sweep.band_check: false)")

    async def _wait_for_tune_active(self, expected: bool, timeout: float,
                                    guard: bool = False) -> bool:
        """Poll ``serial.last_tune_active`` until it equals ``expected``
        or ``timeout`` elapses. Returns True on match. Raises
        asyncio.CancelledError if stop() was requested.

        ``guard`` (used while the carrier is on) also runs
        ``_guard_carrier`` on every poll."""
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if self._stop_requested.is_set():
                raise asyncio.CancelledError()
            if guard:
                self._guard_carrier()
            if self.serial.last_tune_active == expected:
                return True
            await asyncio.sleep(_POLL_INTERVAL)
        return False

    def stop(self) -> None:
        """Request an immediate abort of the running cycle.

        The async ``tune_single`` will see the flag in its next poll
        and raise CancelledError, triggering the finally block (which
        guarantees carrier-off). Safe to call from any thread or
        coroutine."""
        self._stop_requested.set()

    @property
    def is_running(self) -> bool:
        return self._running
