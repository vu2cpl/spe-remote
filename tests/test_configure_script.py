"""Tests for configure.sh, driven end to end with scripted answers.

Each case copies configure.sh and configtool.py into a temporary folder
next to a config.yaml, feeds the prompts on stdin, and then reads the
result twice: with PyYAML, and with the server's own load_config(), so a
file the configurator writes is known to start the server the intended way.

Needs bash and PyYAML (the Python running this test must have it; the
script finds it as python3 on PATH, the same way it does on a Pi with no
venv). Run: python3 tests/test_configure_script.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import yaml  # noqa: E402

from spe.config import load_config  # noqa: E402

FAILURES = []

COMMITTED = (REPO / "config.yaml").read_text()

# A config.yaml from before the radio work: no radio:, no tci:, no tcp:,
# and a flex: block that predates slice_rx / tune_power_watts.
PRE_RADIO = """\
serial:
  port: /dev/ttyUSB0
  baudrate: 115200

server:
  port: 8888
  host: "0.0.0.0"

# Optional FlexRadio control.
flex:
  enabled: false
  host: ""
  port: 4992

logging:
  level: INFO
"""


# Like noderedpi4 after 2026-12-16: a hand-written sweep: block with only
# limits_khz, appended after logging:.
WITH_LIMITS = COMMITTED.rstrip("\n") + """

sweep:
  limits_khz:
    80m: [3500, 3700]     # hand edit
    40m: [7000, 7200]
"""


def check(label, cond, detail=""):
    if cond:
        print(f"[PASS] {label}")
    else:
        FAILURES.append(label)
        print(f"[FAIL] {label} {detail}")


def run(config_text, answers):
    """Run configure.sh on ``config_text`` with ``answers`` as the typed
    lines. Returns (output, resulting config text, return code)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for name in ("configure.sh", "configtool.py"):
            shutil.copy(REPO / name, tmp / name)
        (tmp / "config.yaml").write_text(config_text)
        env = dict(os.environ)
        # No /dev/serial/by-id aliases: the plain "Serial port path" prompt.
        env["SPE_BYID_DIR"] = str(tmp / "no-such-dir")
        # python3 on PATH must be the one with PyYAML (no venv/ here).
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
        proc = subprocess.run(
            ["bash", str(tmp / "configure.sh")],
            input="\n".join(answers) + "\n",
            capture_output=True, text=True, env=env, timeout=60,
        )
        out = proc.stdout + proc.stderr
        return out, (tmp / "config.yaml").read_text(), proc.returncode


def loaded(text):
    """The server's view of a config text, via spe.config.load_config."""
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "config.yaml"
        p.write_text(text)
        return load_config(str(p))


def t1_tci_and_tcp_on_the_committed_config():
    """Pick SunSDR/TCI and switch the raw-TCP port on with its defaults."""
    out, text, rc = run(COMMITTED, [
        "",              # serial port: keep
        "2",             # tune radio: SunSDR / TCI
        "192.168.1.50",  # TCI host
        "", "", "", "",  # port, TRX, mode, drive: keep
        "",              # band plan: keep (none)
        "y",             # enable the raw-TCP port
        "", "", "",      # port, listen address, SWITCH OFF: defaults
        "y",             # apply
    ])
    raw = yaml.safe_load(text)
    check("t1 exit 0", rc == 0, out[-400:])
    check("t1 radio.kind tci", raw["radio"]["kind"] == "tci", str(raw["radio"]))
    check("t1 flex.enabled follows kind", raw["flex"]["enabled"] is False,
          str(raw["flex"]))
    check("t1 stored Flex IP kept", raw["flex"]["host"] == "192.168.1.148")
    check("t1 tci written", raw["tci"] == {"host": "192.168.1.50", "port": 50001,
                                           "trx": 0, "mode": "CW", "tune_drive": 0},
          str(raw["tci"]))
    check("t1 tcp section with defaults",
          raw.get("tcp") == {"enabled": True, "host": "0.0.0.0", "port": 4002,
                             "max_clients": 4, "allow_power_off": False},
          str(raw.get("tcp")))
    check("t1 tcp: above logging:", text.index("\ntcp:") < text.index("\nlogging:"))
    check("t1 comments kept", "# Which radio drives the orchestrated TUNE" in text
          and "# Raw-TCP pass-through" in text)
    cfg = loaded(text)
    check("t1 band plan none: no sweep: section", "sweep" not in raw,
          str(raw.get("sweep")))
    check("t1 server loads tci + tcp",
          (cfg.radio.kind, cfg.tci.host, cfg.tcp.enabled, cfg.tcp.port)
          == ("tci", "192.168.1.50", True, 4002),
          str((cfg.radio.kind, cfg.tci.host, cfg.tcp.enabled, cfg.tcp.port)))
    return text


def t2_none_and_no_tcp():
    """'none' must reach radio.kind. The old script only cleared
    flex.enabled, and radio.kind (which the server goes by) stayed flex."""
    out, text, rc = run(COMMITTED, ["", "3", "", "y"])
    raw = yaml.safe_load(text)
    check("t2 exit 0", rc == 0, out[-400:])
    check("t2 radio.kind none", raw["radio"]["kind"] == "none")
    check("t2 flex.enabled false", raw["flex"]["enabled"] is False)
    check("t2 no tcp: section added", "tcp" not in raw, str(raw.get("tcp")))
    check("t2 server: no radio", loaded(text).radio.kind == "none")
    check("t2 no band-plan question without a radio", "Band plan" not in out)


def t3_rerun_keeps_everything(text):
    """Enter at every prompt on a configured file changes nothing."""
    out, new, rc = run(text, [""] * 16)
    check("t3 exit 0", rc == 0, out[-400:])
    check("t3 nothing to do", "nothing to do" in out, out[-400:])
    check("t3 file unchanged", new == text)


def t4_bad_input_is_asked_again():
    out, text, rc = run(COMMITTED, [
        "", "1", "",                  # serial, Flex, keep its IP
        "abc", "70000", "4993",       # port: two bad answers, then good
        "9", "1",                     # slice: out of range, then good
        "0", "200", "12",             # power: two bad answers, then good
        "",                           # band plan: keep
        "y",                          # enable raw TCP
        "8888", "4003",               # the dashboard's port is refused
        "10.0.0 1", "192.168.1.169",  # a host with a space is refused
        "y",                          # allow SWITCH OFF
        "y",                          # apply
    ])
    raw = yaml.safe_load(text)
    check("t4 exit 0", rc == 0, out[-400:])
    check("t4 flex values", (raw["flex"]["port"], raw["flex"]["slice_rx"],
                             raw["flex"]["tune_power_watts"]) == (4993, 1, 12),
          str(raw["flex"]))
    check("t4 tcp values", (raw["tcp"]["port"], raw["tcp"]["host"],
                            raw["tcp"]["allow_power_off"])
          == (4003, "192.168.1.169", True), str(raw.get("tcp")))
    check("t4 range message", "Enter a whole number from 1 to 65535" in out)
    check("t4 web port refused", "dashboard's own port" in out)
    check("t4 host message", "no spaces or quotes" in out)


def t5_pre_radio_config_gets_flex():
    out, text, rc = run(PRE_RADIO, ["", "1", "192.168.1.148", "", "", "", "", "", "y"])
    raw = yaml.safe_load(text)
    check("t5 exit 0", rc == 0, out[-400:])
    check("t5 radio block created", raw.get("radio") == {"kind": "flex"},
          str(raw.get("radio")))
    check("t5 flex filled in", raw["flex"] == {
        "enabled": True, "host": "192.168.1.148", "port": 4992,
        "slice_rx": 0, "tune_power_watts": 10}, str(raw["flex"]))
    check("t5 no tci: or tcp: added", "tci" not in raw and "tcp" not in raw)
    check("t5 server: flex", loaded(text).radio.kind == "flex")


def t6_tcp_switched_off_keeps_settings(text):
    out, new, rc = run(text, ["", "", "", "", "", "", "", "", "n", "y"])
    raw = yaml.safe_load(new)
    check("t6 exit 0", rc == 0, out[-400:])
    check("t6 tcp off, settings kept",
          raw["tcp"] == {"enabled": False, "host": "0.0.0.0", "port": 4002,
                         "max_clients": 4, "allow_power_off": False},
          str(raw.get("tcp")))
    check("t6 server: tcp off", loaded(new).tcp.enabled is False)


def t7_pick_india():
    """Band plan 4 on a Flex config: a sweep: block with region: vu."""
    out, text, rc = run(COMMITTED, ["", "", "", "", "", "", "4", "", "y"])
    raw = yaml.safe_load(text)
    check("t7 exit 0", rc == 0, out[-400:])
    check("t7 question shown", "4) India (VU)" in out, out[-800:])
    check("t7 region vu", raw.get("sweep") == {"region": "vu"},
          str(raw.get("sweep")))
    check("t7 sweep: above logging:",
          text.index("\nsweep:") < text.index("\nlogging:"))
    check("t7 template comment", "not a licence check" in text)
    cfg = loaded(text)
    lim = cfg.sweep.effective_limits()
    check("t7 server: vu limits",
          cfg.sweep.region == "vu" and lim["80m"] == (3500, 3700)
          and lim["40m"] == (7000, 7200), str((cfg.sweep.region, lim)))
    return text


def t8_existing_limits_block():
    """Region 1 on a file whose sweep: block has only limits_khz: region
    goes into that block, the hand limits stay and still win."""
    out, text, rc = run(WITH_LIMITS, ["", "", "", "", "", "", "1", "", "y"])
    raw = yaml.safe_load(text)
    check("t8 exit 0", rc == 0, out[-400:])
    check("t8 limits_khz note shown", "also has sweep.limits_khz" in out
          and "80m: [3500, 3700]" in out, out[-900:])
    check("t8 region added, limits kept",
          raw.get("sweep") == {"region": "r1",
                               "limits_khz": {"80m": [3500, 3700],
                                              "40m": [7000, 7200]}},
          str(raw.get("sweep")))
    check("t8 one sweep: section", text.count("\nsweep:") == 1)
    check("t8 hand comment kept", "# hand edit" in text)
    lim = loaded(text).sweep.effective_limits()
    check("t8 limits_khz wins over the region",
          lim["80m"] == (3500, 3700) and lim["160m"] == (1810, 2000), str(lim))


def t9_back_to_none(text):
    """none on a file with region: vu writes region: none."""
    out, new, rc = run(text, ["", "", "", "", "", "", "5", "", "y"])
    raw = yaml.safe_load(new)
    check("t9 exit 0", rc == 0, out[-400:])
    check("t9 region none", raw["sweep"]["region"] == "none", str(raw["sweep"]))
    cfg = loaded(new)
    check("t9 server: no limits", cfg.sweep.region == ""
          and cfg.sweep.effective_limits() == {}, str(cfg.sweep))


def t10_bad_choice_keeps(text):
    """An unknown answer keeps the current plan (nothing to write)."""
    out, new, rc = run(text, ["", "", "", "", "", "", "9", "", "y"])
    check("t10 exit 0", rc == 0, out[-400:])
    check("t10 message", "Invalid selection; keeping India (VU)" in out,
          out[-600:])
    check("t10 file unchanged", new == text)


def main():
    configured = t1_tci_and_tcp_on_the_committed_config()
    t2_none_and_no_tcp()
    t3_rerun_keeps_everything(configured)
    t4_bad_input_is_asked_again()
    t5_pre_radio_config_gets_flex()
    t6_tcp_switched_off_keeps_settings(configured)
    india = t7_pick_india()
    t8_existing_limits_block()
    t9_back_to_none(india)
    t10_bad_choice_keeps(india)
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURE(S): {FAILURES}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
