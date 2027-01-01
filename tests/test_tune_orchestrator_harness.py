"""Fake-driven harness for TuneOrchestrator TODO #44 changes.

Exercises: auto-STBY (+restore), band verification (match / mismatch /
auto / unknown), STBY-switch failure, stop-mid-sweep OPERATE restore,
and tune_single's STBY wrap. No hardware, no radio — FakeSerial and
FakeRadio simulate both ends. FakeRadio implements the generic
RadioConnection surface, so these cases cover any backend (Flex over
SmartSDR, SunSDR over TCI), not just the Flex.
"""
import asyncio
import sys
import types

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# spe.config imports pyyaml, which isn't installed Mac-side; the
# radio controller only uses these as type hints, so stub them out.
_fake_cfg = types.ModuleType("spe.config")
_fake_cfg.RadioConfig = object
_fake_cfg.FlexConfig = object
_fake_cfg.TciConfig = object
sys.modules["spe.config"] = _fake_cfg
# spe.serial_handler imports pyserial (also not installed Mac-side);
# the orchestrator only type-hints SerialHandler.
_fake_sh = types.ModuleType("spe.serial_handler")
_fake_sh.SerialHandler = object
sys.modules["spe.serial_handler"] = _fake_sh
# spe.tci reaches for tornado's websocket client (not installed
# Mac-side either); nothing here opens a real TCI socket.
_fake_ws = types.ModuleType("tornado.websocket")
_fake_ws.websocket_connect = None
_fake_ws.WebSocketClientConnection = object
_fake_tornado = types.ModuleType("tornado")
_fake_tornado.websocket = _fake_ws
sys.modules["tornado"] = _fake_tornado
sys.modules["tornado.websocket"] = _fake_ws

from spe.tune_orchestrator import TuneOrchestrator  # noqa: E402
from spe.spe_band_table import band_for_freq as to_band  # noqa: E402


class FakeState:
    def __init__(self, op_status="Stby", band="20m"):
        self.op_status = op_status
        self.band = band
        self.input = "1"
        # What the amp's CSV status says once a tune ends (see
        # FakeRadio's outcomes, which set these).
        self.swr = " 0.00"
        self.aswr = " 0.00"
        self.p_out = "0000"
        self.warnings = ""
        self.error = ""


class FakeSerial:
    """Simulates the amp: 'oper' toggles op_status after a short delay
    (like a CSV frame landing); 'tune' lights the TUNE LED."""

    def __init__(self, op_status="Stby", band="20m", oper_works=True):
        self.state = FakeState(op_status, band)
        self.last_tune_active = False
        self.oper_works = oper_works
        self.commands = []
        # Frame ages as SerialHandler reports them: 0 = a frame just
        # arrived, so every read sees a fresh CSV and RCU frame unless a
        # test (or the "stale" outcome) says otherwise.
        self.last_rcu_age = 0.0
        self.last_state_age = 0.0
        # Amp input whose display line says "CAT FLEX" (None = never seen).
        self.flex_input = None

    def send_command(self, command):
        self.commands.append(command)
        loop = asyncio.get_event_loop()
        # Like the real amp: OPERATE does nothing while it is in TUNE.
        if command == "oper" and self.oper_works and not self.last_tune_active:
            new = "Stby" if self.state.op_status == "Oper" else "Oper"
            loop.call_later(0.15, setattr, self.state, "op_status", new)
        elif command == "tune":
            loop.call_later(0.05, setattr, self, "last_tune_active", True)


class FakeRadio:
    """Implements the generic RadioConnection surface the orchestrator
    drives. ``state`` stands in for whatever cache a real backend fills
    from its own event stream (Flex slice events, TCI's startup dump);
    emptying it simulates a radio whose freq we can't read."""

    def __init__(self, serial, freq_mhz="14.074000", mode="USB"):
        self._serial = serial
        self.state = {0: {"freq": freq_mhz, "mode": mode}}
        self.calls = []
        # Per-freq list of outcomes, one per try (popped in order); a
        # freq with none left tunes "ok". Outcomes:
        #   "ok"          LED off 0.1 s after carrier, ATU SWR 1.00
        #   ("swr", v)    LED off, ATU SWR v
        #   ("warn", w)   LED off, amp warning w (SWR 1.00)
        #   "nopower"     LED off, amp reads 0 W
        #   "hang"        ATU never finishes; the amp gives up (LED off)
        #                 0.1 s after the carrier is cut
        #   "stuck"       like hang, but the LED stays on after too
        #   "stale"       RCU frames stop while the carrier is on
        self.plan = {}
        self._after_off = None
        self._cur_freq = None
        # Does the amp follow the radio's freq over CAT, and how fast?
        self.amp_follows = True
        self.follow_delay = 0.02

    async def set_frequency(self, channel, freq_mhz):
        self.calls.append(("freq", channel, freq_mhz))
        self.state.setdefault(channel, {})["freq"] = f"{freq_mhz:.6f}"
        self._cur_freq = round(freq_mhz, 4)
        band = to_band(freq_mhz)
        if self.amp_follows and band:
            asyncio.get_event_loop().call_later(
                self.follow_delay, setattr, self._serial.state, "band", band)

    async def set_mode(self, channel, mode):
        self.calls.append(("mode", channel, mode))

    async def set_tune_power(self, watts):
        self.calls.append(("tunepower", watts))

    def _next_outcome(self):
        todo = self.plan.get(self._cur_freq) or self.plan.get(None) or []
        return todo.pop(0) if todo else "ok"

    async def tune_carrier(self, on):
        self.calls.append(("carrier", on))
        loop = asyncio.get_event_loop()
        st = self._serial.state
        if not on:
            st.p_out = "0000"
            if self._after_off == "led_off":
                loop.call_later(0.1, setattr, self._serial,
                                "last_tune_active", False)
            self._after_off = None
            return
        out = self._next_outcome()
        kind, arg = (out, None) if isinstance(out, str) else out
        st.p_out, st.swr, st.aswr = "0008", " 1.00", " 1.20"
        st.warnings = st.error = ""
        if kind == "swr":
            st.swr = arg
        elif kind == "warn":
            st.warnings = arg
        elif kind == "nopower":
            st.p_out = "0000"
        if kind in ("hang", "stale"):
            st.swr = " 1.10"
            self._after_off = "led_off"
            if kind == "stale":
                self._serial.last_rcu_age = 99.0
            return
        if kind == "stuck":
            return
        # The amp ends the tune: LED goes off shortly after the carrier.
        loop.call_later(0.1, setattr, self._serial, "last_tune_active", False)

    def snapshot(self, channel):
        st = self.state.get(channel)
        if not st:
            return None
        return {"channel": channel, "freq": st.get("freq"),
                "mode": st.get("mode")}

    async def restore(self, snap):
        if snap is None:
            return
        if snap.get("freq") is not None:
            await self.set_frequency(snap["channel"], float(snap["freq"]))
        if snap.get("mode") is not None:
            await self.set_mode(snap["channel"], snap["mode"])


class FakeController:
    """Stands in for RadioController: owns the connection and knows the
    active backend's kind, channel and tune power."""

    kind = "flex"
    channel = 0
    tune_power_watts = 10

    def __init__(self, radio):
        self._radio = radio

    async def connect(self):
        return self._radio

    async def disconnect(self):
        pass


def make(op_status="Stby", band="20m", freq="14.074000", oper_works=True,
         radio_none=False, mode="USB", sweep_limits=None, band_check=True):
    serial = FakeSerial(op_status, band, oper_works)
    radio = FakeRadio(serial, freq, mode)
    ctrl = FakeController(radio)
    if radio_none:
        async def _none():
            return None
        ctrl.connect = _none
    phases = []
    orch = TuneOrchestrator(serial, ctrl,
                            on_status=lambda p, m: phases.append((p, m)),
                            sweep_limits=sweep_limits, band_check=band_check)
    return orch, serial, radio, phases


def names(phases):
    return [p for p, _ in phases]


FAILURES = []


def check(label, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {label}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


async def t1_sweep_operate_restore():
    """Sweep with amp in OPERATE: auto-STBY, sweep, OPERATE restored."""
    orch, serial, radio, phases = make(op_status="Oper")
    ok = await orch.tune_band("20m")
    ns = names(phases)
    check("t1 sweep succeeds", ok, str(phases))
    check("t1 BAND_CHECKED before STBY_SET",
          ns.index("BAND_CHECKED") < ns.index("STBY_SET"), str(ns))
    check("t1 STBY_SET emitted with toggle",
          any(p == "STBY_SET" and "OPERATE" in m for p, m in phases))
    check("t1 sweep done", "SWEEP_DONE" in ns)
    check("t1 VFO restored", "VFO_RESTORED" in ns)
    check("t1 OPER_RESTORED last-ish",
          ns.index("OPER_RESTORED") > ns.index("SWEEP_DONE"), str(ns))
    check("t1 amp back in Oper", serial.state.op_status == "Oper")
    check("t1 two oper toggles", serial.commands.count("oper") == 2,
          str(serial.commands))


async def t2_sweep_already_stby():
    """Amp already STBY: no toggle, no OPER_RESTORED."""
    orch, serial, radio, phases = make(op_status="Stby")
    ok = await orch.tune_band("20m")
    ns = names(phases)
    check("t2 sweep succeeds", ok, str(phases))
    check("t2 STBY_SET already", any(
        p == "STBY_SET" and "already" in m for p, m in phases))
    check("t2 no OPER_RESTORED", "OPER_RESTORED" not in ns, str(ns))
    check("t2 no oper toggle", "oper" not in serial.commands)
    check("t2 amp still Stby", serial.state.op_status == "Stby")


async def t3_radio_rules_override():
    """Radio on 20m, sweep requested 40m: radio rules — sweeps 20m."""
    orch, serial, radio, phases = make(op_status="Oper", freq="14.074000")
    ok = await orch.tune_band("40m")
    ns = names(phases)
    check("t3 sweep succeeds on radio band", ok, str(phases))
    check("t3 BAND_CHECKED says overriding",
          any(p == "BAND_CHECKED" and "overriding" in m and "20m" in m
              for p, m in phases), str(phases))
    check("t3 swept 20m freqs (not 40m)",
          all(14.0 < c[2] < 14.35 for c in radio.calls if c[0] == "freq"),
          str(radio.calls))
    check("t3 OPERATE restored", "OPER_RESTORED" in ns)


async def t4_auto_band():
    """tune_band('auto') derives 20m from the slice freq."""
    orch, serial, radio, phases = make(freq="14.200000")
    ok = await orch.tune_band("auto")
    check("t4 auto sweep succeeds", ok, str(phases))
    check("t4 BAND_CHECKED says sweeping it",
          any(p == "BAND_CHECKED" and "20m" in m for p, m in phases),
          str(phases))
    check("t4 swept 20m freqs",
          any(c[0] == "freq" and 14.0 < c[2] < 14.35 for c in radio.calls))


async def t5_stby_switch_fails():
    """Amp ignores the OPERATE toggle: FAIL, no tune."""
    orch, serial, radio, phases = make(op_status="Oper", oper_works=False)
    ok = await orch.tune_band("20m")
    check("t5 sweep refused", not ok)
    check("t5 FAIL mentions STBY",
          any(p == "FAIL" and "STBY" in m for p, m in phases), str(phases))
    check("t5 no tune sent", "tune" not in serial.commands)
    check("t5 no OPER_RESTORED (we never got to STBY)",
          "OPER_RESTORED" not in names(phases))


async def t6_stop_mid_sweep_restores_operate():
    """stop() mid-sweep: ABORT, and OPERATE still restored."""
    orch, serial, radio, phases = make(op_status="Oper")
    task = asyncio.ensure_future(orch.tune_band("20m"))
    # Wait until the first cycle is underway, then stop.
    while "CARRIER_ON" not in names(phases):
        await asyncio.sleep(0.02)
    orch.stop()
    ok = await task
    ns = names(phases)
    check("t6 sweep aborted", not ok)
    check("t6 ABORT emitted", "ABORT" in ns, str(ns))
    check("t6 OPER_RESTORED after abort", "OPER_RESTORED" in ns, str(ns))
    check("t6 amp back in Oper", serial.state.op_status == "Oper")
    check("t6 carrier off ran",
          radio.calls and ("carrier", False) in radio.calls)


async def t7_single_operate_restore():
    """tune_single with amp in OPERATE: STBY wrap + restore."""
    orch, serial, radio, phases = make(op_status="Oper")
    ok = await orch.tune_single()
    ns = names(phases)
    check("t7 single succeeds", ok, str(phases))
    check("t7 STBY_SET", "STBY_SET" in ns)
    check("t7 OPER_RESTORED", "OPER_RESTORED" in ns)
    check("t7 amp back in Oper", serial.state.op_status == "Oper")


async def t8_unknown_band():
    # Radio parked outside every ham band, so the explicit request is
    # what counts — and it's not a band the table knows.
    orch, serial, radio, phases = make(freq="9.500000")
    ok = await orch.tune_band("2m")
    check("t8 unknown band refused", not ok)
    check("t8 FAIL says unknown",
          any(p == "FAIL" and "Unknown band" in m for p, m in phases),
          str(phases))


async def t9_channel_unknown_trusts_request():
    """No radio state: explicit request trusted with a note (short wait)."""
    orch, serial, radio, phases = make(op_status="Stby")
    radio.state = {}
    ok = await orch.tune_band("20m")
    check("t9 sweep proceeds on trust", ok, str(phases))
    check("t9 BAND_CHECKED unknown note",
          any(p == "BAND_CHECKED" and "unknown" in m for p, m in phases),
          str(phases))


async def t11_digu_tunes_in_cw():
    """DIGU channel: mode flips to CW for the tune, DIGU restored after."""
    orch, serial, radio, phases = make(mode="DIGU")
    ok = await orch.tune_band("20m")
    check("t11 sweep succeeds", ok, str(phases))
    check("t11 MODE_SET emitted",
          any(p == "MODE_SET" and "CW" in m and "DIGU" in m
              for p, m in phases), str(phases))
    mode_calls = [c for c in radio.calls if c[0] == "mode"]
    check("t11 CW set then DIGU restored",
          mode_calls[:1] == [("mode", 0, "CW")] and
          mode_calls[-1] == ("mode", 0, "DIGU"), str(mode_calls))


async def t12_cw_mode_untouched():
    """Channel already CW: no MODE_SET, no mode commands."""
    orch, serial, radio, phases = make(mode="CW")
    ok = await orch.tune_band("20m")
    check("t12 sweep succeeds", ok, str(phases))
    check("t12 no MODE_SET", "MODE_SET" not in names(phases))
    check("t12 mode restore is CW (harmless)",
          all(c[2] == "CW" for c in radio.calls if c[0] == "mode"),
          str(radio.calls))


async def t13_restore_failure_is_not_vfo_restored():
    """A backend that raises from restore() must surface as FAIL, not a
    VFO_RESTORED the radio never honoured — the slice/TRX is still
    parked on the last swept sub-band. Both backends re-raise now
    (spe/tci.py and spe/flex.py), so this covers either."""
    orch, serial, radio, phases = make(op_status="Oper")

    async def dead_link(snap):
        raise ConnectionError("link dropped")
    radio.restore = dead_link

    await orch.tune_single()
    check("t13 no false VFO_RESTORED",
          "VFO_RESTORED" not in names(phases), str(names(phases)))
    check("t13 FAIL says it was the restore",
          any(p == "FAIL" and "VFO restore" in m for p, m in phases),
          str(phases))
    check("t13 amp still handed back to OPERATE",
          "OPER_RESTORED" in names(phases) and serial.state.op_status == "Oper",
          str(names(phases)))


async def t10_radio_unreachable():
    orch, serial, radio, phases = make(op_status="Oper", radio_none=True)
    ok = await orch.tune_band("20m")
    check("t10 refused", not ok)
    check("t10 no oper toggle", "oper" not in serial.commands)
    check("t10 amp untouched", serial.state.op_status == "Oper")


def swept(phases):
    """Sub-band freqs (MHz) the sweep stepped through, from SWEEP_STEP."""
    return [float(m.split(": ")[1].split()[0])
            for p, m in phases if p == "SWEEP_STEP"]


VU_LIMITS = {"80m": (3500, 3700), "40m": (7000, 7200)}


async def t14_80m_sweep_limit():
    """80m limited to 3500-3700 kHz: 10 centres, 3.510-3.690 MHz."""
    orch, serial, radio, phases = make(band="80m", freq="3.573000",
                                       sweep_limits=VU_LIMITS)
    ok = await orch.tune_band("80m")
    fs = swept(phases)
    check("t14 sweep succeeds", ok, str(phases))
    check("t14 ten sub-bands 3.510-3.690",
          len(fs) == 10 and abs(fs[0] - 3.51) < 1e-9
          and abs(fs[-1] - 3.69) < 1e-9, str(fs))
    check("t14 nothing above 3.700", all(f <= 3.7 for f in fs), str(fs))
    check("t14 SWEEP_STARTED names the limit",
          any(p == "SWEEP_STARTED" and "limited to 3500-3700 kHz" in m
              and "15 outside skipped" in m for p, m in phases),
          str(phases))
    check("t14 tune keyed per sub-band",
          serial.commands.count("tune") == 10, str(serial.commands))


async def t15_40m_sweep_limit():
    """40m limited to 7000-7200 kHz: 8 centres, 7.013-7.188 MHz."""
    orch, serial, radio, phases = make(band="40m", freq="7.074000",
                                       sweep_limits=VU_LIMITS)
    ok = await orch.tune_band("40m")
    fs = swept(phases)
    check("t15 sweep succeeds", ok, str(phases))
    check("t15 eight sub-bands 7.013-7.188",
          len(fs) == 8 and abs(fs[0] - 7.013) < 1e-9
          and abs(fs[-1] - 7.188) < 1e-9, str(fs))
    check("t15 nothing above 7.200", all(f <= 7.2 for f in fs), str(fs))


async def t16_unlimited_band_unchanged():
    """A band with no limit (20m) still sweeps all 7 in-band centres."""
    orch, serial, radio, phases = make(sweep_limits=VU_LIMITS)
    ok = await orch.tune_band("20m")
    fs = swept(phases)
    check("t16 sweep succeeds", ok, str(phases))
    check("t16 seven 20m sub-bands", len(fs) == 7, str(fs))
    check("t16 no limit note",
          not any(p == "SWEEP_STARTED" and "limited" in m
                  for p, m in phases), str(phases))


async def t17_limit_leaves_nothing():
    """A limit with no centre inside FAILs before the amp is touched."""
    orch, serial, radio, phases = make(op_status="Oper", band="80m",
                                       freq="3.573000",
                                       sweep_limits={"80m": (3995, 3999)})
    ok = await orch.tune_band("80m")
    check("t17 refused", not ok)
    check("t17 FAIL names the limit",
          any(p == "FAIL" and "3995-3999 kHz" in m for p, m in phases),
          str(phases))
    check("t17 nothing keyed", "tune" not in serial.commands,
          str(serial.commands))
    check("t17 amp untouched", serial.state.op_status == "Oper"
          and "oper" not in serial.commands, str(serial.commands))


def msgs(phases, phase):
    return [m for p, m in phases if p == phase]


async def t18_result_checked_on_pass():
    """A good tune is judged before the carrier drops: TUNE_CHECKED with
    the ATU SWR, then CARRIER_OFF, then SUCCESS."""
    orch, serial, radio, phases = make()
    ok = await orch.tune_single()
    ns = names(phases)
    check("t18 single passes", ok, str(phases))
    check("t18 TUNE_CHECKED names ATU SWR and antenna",
          any("ATU SWR 1.00 (antenna 1.20)" in m
              for m in msgs(phases, "TUNE_CHECKED")), str(phases))
    check("t18 checked before carrier off",
          ns.index("TUNE_CHECKED") < ns.index("CARRIER_OFF"), str(ns))
    check("t18 one try", serial.commands.count("tune") == 1,
          str(serial.commands))


async def t19_high_swr_three_tries_then_fail():
    """ATU SWR over 1.5 every time: 3 tries, then FAIL with the reading."""
    orch, serial, radio, phases = make()
    radio.plan[None] = [("swr", " 1.80")] * 3
    ok = await orch.tune_single()
    check("t19 fails", not ok, str(phases))
    check("t19 three tries", serial.commands.count("tune") == 3,
          str(serial.commands))
    check("t19 two TUNE_RETRY",
          msgs(phases, "TUNE_RETRY")[:1] == [
              "attempt 2 of 3 (last: ATU SWR 1.80 (antenna 1.20), 8 W: "
              "over the 1.5 limit)"]
          and len(msgs(phases, "TUNE_RETRY")) == 2, str(phases))
    check("t19 no TUNE_CHECKED", "TUNE_CHECKED" not in names(phases))
    check("t19 carrier off after every try",
          radio.calls.count(("carrier", False)) == 3, str(radio.calls))


async def t20_retry_then_pass():
    """High SWR once, then a good tune: passes on the second try."""
    orch, serial, radio, phases = make()
    radio.plan[None] = [("swr", " 2.40")]
    ok = await orch.tune_single()
    check("t20 passes on retry", ok, str(phases))
    check("t20 two tries", serial.commands.count("tune") == 2,
          str(serial.commands))
    check("t20 one TUNE_RETRY", len(msgs(phases, "TUNE_RETRY")) == 1)


async def t21_warning_fails_ignored_one_passes():
    orch, serial, radio, phases = make()
    radio.plan[None] = [("warn", "SWR ANTENNA")] * 3
    ok = await orch.tune_single()
    check("t21 SWR ANTENNA warning fails", not ok and any(
        "amp warning: SWR ANTENNA" in m for m in msgs(phases, "FAIL")),
        str(phases))
    orch, serial, radio, phases = make()
    radio.plan[None] = [("warn", "POWER SWITCH HELD BY REMOTE")]
    ok = await orch.tune_single()
    check("t21 remote-power warning ignored", ok, str(phases))


async def t22_no_power_fails():
    orch, serial, radio, phases = make()
    radio.plan[None] = ["nopower"] * 3
    ok = await orch.tune_single()
    check("t22 0 W fails", not ok and any(
        "no power" in m for m in msgs(phases, "FAIL")), str(phases))


async def t23_slow_atu_then_pass():
    """ATU still searching at the limit: carrier cut, amp leaves TUNE by
    itself, the retry passes."""
    orch, serial, radio, phases = make()
    radio.plan[None] = ["hang"]
    ok = await orch.tune_single()
    check("t23 passes on retry", ok, str(phases))
    check("t23 first try says didn't finish",
          any("didn't finish within" in m
              for m in msgs(phases, "TUNE_FAILED")), str(phases))
    check("t23 no FAIL, so clients keep Stop enabled",
          "FAIL" not in names(phases), str(phases))
    check("t23 two tries", serial.commands.count("tune") == 2,
          str(serial.commands))


async def t24_sweep_continues_past_failed_subbands():
    """40m: 7.013 fails the SWR check 3 times, 7.188 never finishes 3
    times. Every sub-band is still visited; the sweep ends in FAIL
    naming both, and the VFO is restored."""
    orch, serial, radio, phases = make(band="40m", freq="7.074000",
                                       sweep_limits=VU_LIMITS)
    radio.plan[7.013] = [("swr", " 1.90")] * 3
    radio.plan[7.188] = ["hang"] * 3
    ok = await orch.tune_band("40m")
    fs = swept(phases)
    fails = msgs(phases, "FAIL")
    check("t24 returns False", not ok)
    check("t24 all 8 visited", len(fs) == 8, str(fs))
    check("t24 tune sent 6 + 3 + 3 times",
          serial.commands.count("tune") == 12, str(serial.commands))
    sub_fails = msgs(phases, "SUBBAND_FAILED")
    check("t24 SUBBAND_FAILED for 1/8 and 8/8",
          [m[:30] for m in sub_fails] == ["1/8: 7.0130 MHz after 3 tries:",
                                          "8/8: 7.1880 MHz after 3 tries:"],
          str(sub_fails))
    check("t24 one FAIL only, and it is the last phase",
          len(fails) == 1 and phases[-1][0] == "FAIL", str(names(phases)))
    check("t24 summary names both and 6/8",
          any(m.startswith("40m sweep finished: 6/8 sub-bands tuned; "
                           "failed: 7.0130 MHz (") and "7.1880 MHz (ATU "
              "didn't finish" in m for m in fails), str(fails))
    check("t24 no SWEEP_DONE", "SWEEP_DONE" not in names(phases))
    check("t24 VFO restored", "VFO_RESTORED" in names(phases))
    check("t24 radio left on the operator's freq",
          radio.state[0]["freq"] == "7.074000", str(radio.state))


async def t25_frames_lost_cuts_carrier_and_stops():
    """RCU frames stop while the carrier is on: carrier cut at once, no
    retry, the sweep stops."""
    orch, serial, radio, phases = make(band="40m", freq="7.074000",
                                       sweep_limits=VU_LIMITS)
    radio.plan[7.013] = ["stale"]
    ok = await orch.tune_band("40m")
    fails = msgs(phases, "FAIL")
    check("t25 returns False", not ok)
    check("t25 FAIL says no display frame",
          any("no display frame from the amp" in m and "carrier cut" in m
              for m in fails), str(fails))
    check("t25 one try only", serial.commands.count("tune") == 1,
          str(serial.commands))
    check("t25 carrier off ran", ("carrier", False) in radio.calls)
    check("t25 sweep stopped",
          any("sweep stopped (0/8 tuned)" in m for m in fails), str(fails))
    check("t25 VFO restored", "VFO_RESTORED" in names(phases))


async def t26_amp_stuck_in_tune_stops_sweep():
    """The amp never leaves TUNE after a failed try: no retry (the
    preflight would refuse), the sweep stops."""
    orch, serial, radio, phases = make(band="40m", freq="7.074000",
                                       sweep_limits=VU_LIMITS)
    radio.plan[7.013] = ["stuck"]
    ok = await orch.tune_band("40m")
    fails = msgs(phases, "FAIL")
    check("t26 returns False", not ok)
    check("t26 one try only", serial.commands.count("tune") == 1,
          str(serial.commands))
    check("t26 FAIL says still in TUNE mode",
          any("still in TUNE mode" in m and "sweep stopped" in m
              for m in fails), str(fails))


async def t27_stop_between_tries_sends_no_more_tune():
    """stop() after a failed try, before the next: ABORT, no further TUNE
    key, OPERATE and VFO handed back."""
    orch, serial, radio, phases = make(op_status="Oper")
    radio.plan[None] = ["hang"] * 3
    task = asyncio.ensure_future(orch.tune_single())
    while "CARRIER_OFF" not in names(phases):
        await asyncio.sleep(0.01)
    orch.stop()
    ok = await task
    ns = names(phases)
    check("t27 returns False", not ok)
    check("t27 ABORT emitted", "ABORT" in ns, str(ns))
    check("t27 one TUNE key only", serial.commands.count("tune") == 1,
          str(serial.commands))
    check("t27 OPERATE and VFO restored",
          "OPER_RESTORED" in ns and "VFO_RESTORED" in ns, str(ns))


async def t28_carrier_off_failure_stops_the_sweep():
    """The tune passes but the carrier won't switch off: the sweep must
    stop there, not key the next sub-band."""
    orch, serial, radio, phases = make(band="40m", freq="7.074000",
                                       sweep_limits=VU_LIMITS)
    real = radio.tune_carrier

    async def no_off(on):
        if not on:
            raise ConnectionError("link dropped")
        await real(on)
    radio.tune_carrier = no_off
    ok = await orch.tune_band("40m")
    check("t28 returns False", not ok, str(phases))
    check("t28 one sub-band only", len(swept(phases)) == 1, str(phases))
    check("t28 closing FAIL names the carrier",
          phases[-1][0] == "FAIL" and "carrier-off failed" in phases[-1][1],
          str(phases[-1]))
    check("t28 no SUCCESS", "SUCCESS" not in names(phases))


async def t29_restore_problem_kept_in_closing_fail():
    """A failed tune plus a failed OPERATE restore: the closing FAIL,
    the line left on screen, says both."""
    orch, serial, radio, phases = make(op_status="Oper")
    radio.plan[None] = ["nopower"] * 3
    real = serial.send_command

    def send(cmd):
        # STBY works, going back to OPERATE doesn't.
        if cmd == "oper" and serial.state.op_status == "Stby":
            serial.commands.append(cmd)
            return
        real(cmd)
    serial.send_command = send
    to.OPER_SWITCH_TIMEOUT, keep = 0.3, to.OPER_SWITCH_TIMEOUT
    try:
        ok = await orch.tune_single()
    finally:
        to.OPER_SWITCH_TIMEOUT = keep
    p, m = phases[-1]
    check("t29 closing FAIL says both", not ok and p == "FAIL"
          and "no power" in m and "couldn't restore OPERATE" in m, str(m))


async def t30_amp_not_following_keys_nothing():
    """2026-12-23: radio on 10m, amp stuck on 40m. No TUNE key, no
    carrier, no retry; VFO and OPERATE handed back."""
    orch, serial, radio, phases = make(op_status="Oper", band="40m",
                                       freq="28.074000")
    radio.amp_follows = False
    ok = await orch.tune_band("40m")
    p, m = phases[-1]
    check("t30 returns False", not ok, str(phases))
    check("t30 no TUNE key", "tune" not in serial.commands,
          str(serial.commands))
    check("t30 no carrier", ("carrier", True) not in radio.calls)
    check("t30 closing FAIL names both bands", p == "FAIL"
          and "amp is on 40m, radio on 10m" in m and "nothing keyed" in m
          and "(0/17 tuned)" in m, str(m))
    check("t30 no retry, one step", "TUNE_RETRY" not in names(phases)
          and len(swept(phases)) == 1, str(names(phases)))
    check("t30 VFO and OPERATE restored", {"VFO_RESTORED", "OPER_RESTORED"}
          <= set(names(phases)), str(names(phases)))


async def t31_amp_follows_late():
    """The amp needs a moment after a band change: wait, then tune."""
    orch, serial, radio, phases = make(band="40m", freq="28.074000",
                                       sweep_limits={"10m": (28000, 28200)})
    radio.follow_delay = 0.2
    ok = await orch.tune_band("10m")
    check("t31 sweep passes once the amp follows", ok, str(phases))


async def t32_amp_leaves_band_mid_carrier():
    """The amp drops back to 40m with the carrier on: cut it, stop."""
    orch, serial, radio, phases = make(band="10m", freq="28.074000")
    radio.plan[28.05] = ["hang"]
    real = radio.tune_carrier

    async def flip(on):
        await real(on)
        if on:
            asyncio.get_event_loop().call_later(
                0.1, setattr, serial.state, "band", "40m")
    radio.tune_carrier = flip
    ok = await orch.tune_band("10m")
    p, m = phases[-1]
    check("t32 returns False", not ok, str(phases))
    check("t32 closing FAIL says the amp changed band", p == "FAIL"
          and "amp changed to 40m during the tune, radio on 10m" in m
          and "carrier cut" in m, str(m))
    check("t32 one try, carrier off", serial.commands.count("tune") == 1
          and radio.calls.count(("carrier", False)) == 1, str(radio.calls))


async def t33_band_check_off():
    """band_check off (no CAT link): the old behaviour, the amp's band is
    not compared."""
    orch, serial, radio, phases = make(band="40m", band_check=False)
    radio.amp_follows = False
    ok = await orch.tune_band("20m")
    check("t33 sweep runs", ok, str(phases))


async def t34_stale_status_keys_nothing():
    """The band matches, but the amp's status frames stopped long ago."""
    orch, serial, radio, phases = make()
    serial.last_state_age = 99.0
    ok = await orch.tune_single()
    check("t34 refuses, nothing keyed", not ok
          and "tune" not in serial.commands
          and "no fresh status" in phases[-1][1], str(phases))


async def t35_single_tune_checks_band_too():
    orch, serial, radio, phases = make(band="40m")   # radio on 20m
    ok = await orch.tune_single()
    check("t35 refuses, nothing keyed", not ok
          and "tune" not in serial.commands
          and "amp is on 40m, radio on 20m" in phases[-1][1], str(phases))


async def t36_other_input_same_band():
    """Both radios on 20m, amp on the other radio's input: the bands
    agree, but the Flex isn't on that input. Nothing keyed."""
    orch, serial, radio, phases = make(op_status="Oper")
    serial.flex_input, serial.state.input = "1", "2"
    ok = await orch.tune_band("20m")
    p, m = phases[-1]
    check("t36 returns False", not ok, str(phases))
    check("t36 no TUNE key, no carrier", "tune" not in serial.commands
          and ("carrier", True) not in radio.calls, str(serial.commands))
    check("t36 closing FAIL names both inputs", p == "FAIL"
          and "amp is on input 2, the Flex is on input 1" in m, str(m))
    check("t36 no retry", "TUNE_RETRY" not in names(phases))
    check("t36 VFO and OPERATE restored", {"VFO_RESTORED", "OPER_RESTORED"}
          <= set(names(phases)), str(names(phases)))


async def t37_follows_where_flex_is():
    """The Flex is on input 2: input 2 tunes, input 1 doesn't."""
    orch, serial, radio, phases = make()
    serial.flex_input = serial.state.input = "2"
    check("t37 tunes on input 2", await orch.tune_single(), str(phases))
    serial.state.input = "1"
    ok = await orch.tune_single()
    check("t37 refuses on input 1", not ok
          and "amp is on input 1, the Flex is on input 2" in phases[-1][1],
          str(phases[-1]))


async def t38_flex_never_shown():
    """The display never said CAT FLEX (another CAT type): no input check."""
    orch, serial, radio, phases = make()
    serial.state.input = "2"
    check("t38 tunes", await orch.tune_single(), str(phases))


async def t39_input_checked_without_band_check():
    orch, serial, radio, phases = make(band="40m", band_check=False)
    serial.flex_input, serial.state.input = "1", "2"
    ok = await orch.tune_single()
    check("t39 refuses, nothing keyed", not ok
          and "tune" not in serial.commands
          and "input 2" in phases[-1][1], str(phases))


async def t40_input_changes_mid_carrier():
    """Someone presses INPUT with the carrier on: cut it, stop."""
    orch, serial, radio, phases = make(band="10m", freq="28.074000")
    serial.flex_input = "1"
    radio.plan[28.05] = ["hang"]
    real = radio.tune_carrier

    async def flip(on):
        await real(on)
        if on:
            asyncio.get_event_loop().call_later(
                0.1, setattr, serial.state, "input", "2")
    radio.tune_carrier = flip
    ok = await orch.tune_band("10m")
    p, m = phases[-1]
    check("t40 closing FAIL, carrier cut", not ok and p == "FAIL"
          and "amp switched from input 1 to input 2 during the tune" in m
          and "carrier cut" in m, str(m))
    check("t40 one try, carrier off", serial.commands.count("tune") == 1
          and radio.calls.count(("carrier", False)) == 1, str(radio.calls))


async def t41_other_radio_kind():
    """A SunSDR (TCI) does the tuning: where the Flex is doesn't matter."""
    orch, serial, radio, phases = make()
    orch.radio_controller.kind = "tci"
    serial.flex_input, serial.state.input = "1", "2"
    check("t41 tunes", await orch.tune_single(), str(phases))


async def t42_input_named_before_band():
    """Manoj's 2026-12-23 test: input 2, other radio on 60m. The message
    names the input, not a CAT fault."""
    orch, serial, radio, phases = make(band="60m", freq="7.113700")
    radio.amp_follows = False
    serial.flex_input, serial.state.input = "1", "2"
    ok = await orch.tune_band("60m")
    m = phases[-1][1]
    check("t42 names the input", not ok and "amp is on input 2" in m
          and "CAT link" not in m, str(m))


async def t43_operate_restored_after_amp_leaves_tune():
    """On the amp, 2026-12-23 19:26:22: input changed after the TUNE LED
    came on, before the carrier. The amp sat in TUNE and ignored the
    OPERATE key. Wait for it to leave TUNE, then send the key once."""
    orch, serial, radio, phases = make(op_status="Oper")
    serial.flex_input = "1"
    real, seen = serial.send_command, []

    def send(cmd):
        seen.append((cmd, serial.last_tune_active))
        real(cmd)
        if cmd == "tune":
            loop = asyncio.get_event_loop()
            loop.call_later(0.02, setattr, serial.state, "input", "2")
            loop.call_later(0.5, setattr, serial, "last_tune_active", False)
    serial.send_command = send
    ok = await orch.tune_band("20m")
    ns = names(phases)
    check("t43 stopped without a carrier", not ok
          and ("carrier", True) not in radio.calls, str(phases))
    check("t43 amp back in OPERATE", serial.state.op_status == "Oper"
          and "OPER_RESTORED" in ns, str(ns))
    check("t43 waited, then one OPERATE key", "OPER_WAIT" in ns
          and seen == [("oper", False), ("tune", False), ("oper", False)],
          str(seen))
    check("t43 one FAIL, last", ns.count("FAIL") == 1 and ns[-1] == "FAIL"
          and "OPERATE" not in phases[-1][1], str(phases[-1]))


async def t44_amp_never_leaves_tune():
    """The amp stays in TUNE: say so in the one closing FAIL."""
    orch, serial, radio, phases = make(op_status="Oper")
    serial.flex_input = "1"
    real = serial.send_command

    def send(cmd):
        real(cmd)
        if cmd == "tune":
            asyncio.get_event_loop().call_later(
                0.02, setattr, serial.state, "input", "2")
    serial.send_command = send
    to.OPER_SWITCH_TIMEOUT, keep = 0.3, to.OPER_SWITCH_TIMEOUT
    try:
        await orch.tune_band("20m")
    finally:
        to.OPER_SWITCH_TIMEOUT = keep
    ns = names(phases)
    check("t44 one FAIL, last, says both", ns.count("FAIL") == 1
          and ns[-1] == "FAIL" and "amp switched from input 1" in phases[-1][1]
          and "couldn't restore OPERATE" in phases[-1][1], str(phases[-2:]))


async def t45_stop_mid_tune_restores_operate():
    """Stop pressed with the carrier on: the amp leaves TUNE a little
    later, and OPERATE still comes back."""
    orch, serial, radio, phases = make(op_status="Oper")
    radio.plan[None] = ["hang"]
    task = asyncio.ensure_future(orch.tune_single())
    while ("carrier", True) not in radio.calls:
        await asyncio.sleep(0.01)
    orch.stop()
    await task
    check("t45 aborted, amp back in OPERATE", "ABORT" in names(phases)
          and "OPER_RESTORED" in names(phases)
          and serial.state.op_status == "Oper", str(phases))


async def t46_menu_open_no_tune():
    """A SET menu open on the amp: no TUNE key, no carrier, the sweep
    stops with one FAIL that says why, and OPERATE comes back."""
    orch, serial, radio, phases = make(op_status="Oper")
    serial.last_menu_open = True
    seen = []
    real = serial.send_command

    def send(cmd):
        seen.append(cmd)
        real(cmd)
    serial.send_command = send
    ok = await orch.tune_band("20m")
    ns = names(phases)
    check("t46 sweep refused", not ok and "tune" not in seen
          and ("carrier", True) not in radio.calls, f"{seen} {radio.calls}")
    check("t46 one FAIL, last, names the menu", ns.count("FAIL") == 1
          and ns[-1] == "FAIL" and "SET menu" in phases[-1][1], str(phases[-1]))
    check("t46 OPERATE restored", "OPER_RESTORED" in ns
          and serial.state.op_status == "Oper", str(ns))

    # The same flag from a display frame that is long gone doesn't count.
    orch, serial, radio, phases = make()
    serial.last_menu_open, serial.last_rcu_age = True, 99.0
    await orch.tune_single()
    check("t46 stale menu flag: the frame check fails first, not the menu",
          "SET menu" not in " ".join(m for _, m in phases), str(phases[-2:]))


async def main():
    for t in (t1_sweep_operate_restore, t2_sweep_already_stby,
              t3_radio_rules_override, t4_auto_band, t5_stby_switch_fails,
              t6_stop_mid_sweep_restores_operate, t7_single_operate_restore,
              t8_unknown_band, t9_channel_unknown_trusts_request,
              t10_radio_unreachable, t11_digu_tunes_in_cw,
              t12_cw_mode_untouched, t13_restore_failure_is_not_vfo_restored,
              t14_80m_sweep_limit, t15_40m_sweep_limit,
              t16_unlimited_band_unchanged, t17_limit_leaves_nothing,
              t18_result_checked_on_pass, t19_high_swr_three_tries_then_fail,
              t20_retry_then_pass, t21_warning_fails_ignored_one_passes,
              t22_no_power_fails, t23_slow_atu_then_pass,
              t24_sweep_continues_past_failed_subbands,
              t25_frames_lost_cuts_carrier_and_stops,
              t26_amp_stuck_in_tune_stops_sweep,
              t27_stop_between_tries_sends_no_more_tune,
              t28_carrier_off_failure_stops_the_sweep,
              t29_restore_problem_kept_in_closing_fail,
              t30_amp_not_following_keys_nothing,
              t31_amp_follows_late, t32_amp_leaves_band_mid_carrier,
              t33_band_check_off, t34_stale_status_keys_nothing,
              t35_single_tune_checks_band_too,
              t36_other_input_same_band, t37_follows_where_flex_is,
              t38_flex_never_shown, t39_input_checked_without_band_check,
              t40_input_changes_mid_carrier, t41_other_radio_kind,
              t42_input_named_before_band,
              t43_operate_restored_after_amp_leaves_tune,
              t44_amp_never_leaves_tune, t45_stop_mid_tune_restores_operate,
              t46_menu_open_no_tune):
        await t()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURE(S): {FAILURES}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    # Shrink the inter-cycle pause so the full-sweep tests run fast.
    import spe.tune_orchestrator as to
    orig_sleep = asyncio.sleep

    async def fast_sleep(t):
        await orig_sleep(min(t, 0.05))
    to.asyncio.sleep = fast_sleep
    # Shrink the waits too (they run on the loop clock, not sleep).
    to.TUNE_SWEEP_TIMEOUT = 0.4
    to.TUNE_EXIT_TIMEOUT = 0.4
    to.RESULT_SETTLE = 0.02
    to.RESULT_TIMEOUT = 0.3
    to.AMP_BAND_TIMEOUT = 0.4
    to.OPER_TUNE_EXIT_TIMEOUT = 0.8
    asyncio.run(main())
