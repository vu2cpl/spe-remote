#!/usr/bin/env python3
"""WebSocket commands added with the SPE-dash ideas (2027-01-01):

* ``oper`` goes through the OPERATE failsafe when one is configured,
  straight to the serial handler when not;
* ``set_temp_unit:auto|C|F`` sets the unit setting and persists it to the
  config file the server was started with (it used to write ./config.yaml);
* ``broadcast_notice`` sends ``{"amp_notice", "level", "ts"}`` with no
  ``op_status`` (clients must never take it for a state);
* ``persist_temperature_unit`` writes ``auto`` back to a config.yaml
  (only when PyYAML is installed, as spe.config imports it).

    python3 tests/test_ws_commands.py     # tornado is stubbed out
"""
import json
import shutil
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILURES = []


def check(label, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


# --- the real persist function first, while spe.config is still real -----
try:
    import yaml  # noqa: F401
    from spe.config import normalise_temperature_unit, persist_temperature_unit
    have_yaml = True
except ImportError:
    have_yaml = False

if have_yaml:
    tmp = Path(tempfile.mkdtemp())
    try:
        cfg = tmp / "config.yaml"
        shutil.copy(ROOT / "config.yaml", cfg)
        check("committed config.yaml says auto",
              "  temperature_unit: auto    # auto, C or F" in cfg.read_text())
        check("persist C", persist_temperature_unit("C", str(cfg))
              and "  temperature_unit: C    # auto, C or F" in cfg.read_text())
        check("persist auto again", persist_temperature_unit("Auto", str(cfg))
              and "  temperature_unit: auto    # auto, C or F" in cfg.read_text())
        from spe.config import load_config
        check("load_config reads auto",
              load_config(str(cfg)).amp.temperature_unit == "auto")
    finally:
        shutil.rmtree(tmp)
    check("normalise", [normalise_temperature_unit(x) for x in
                        ("auto", "AUTO", "c", "Celsius", "f", "", "x")]
          == ["auto", "auto", "C", "C", "F", "C", "C"])
else:
    print("(PyYAML not installed: persist_temperature_unit not tried)")

# --- stubs: tornado and spe.config ------------------------------------------
_t_ws = types.ModuleType("tornado.websocket")
_t_ws.WebSocketHandler = type("WebSocketHandler", (), {"__init__": lambda *a, **k: None})
_t_ws.WebSocketClosedError = type("WebSocketClosedError", (Exception,), {})
_tornado = types.ModuleType("tornado")
_tornado.websocket = _t_ws
PERSISTED = []
_cfg = types.ModuleType("spe.config")
_cfg.persist_temperature_unit = lambda unit, path="config.yaml": PERSISTED.append((unit, path)) or True
for name in list(sys.modules):
    if name == "spe.websocket_handler":
        del sys.modules[name]
sys.modules.update({"tornado": _tornado, "tornado.websocket": _t_ws,
                    "spe.config": _cfg})

from spe.websocket_handler import AmplifierWebSocket  # noqa: E402


class FakeSerial:
    def __init__(self):
        self.sent, self.units = [], []

    def send_command(self, name):
        self.sent.append(name)

    def set_temperature_unit(self, unit):
        self.units.append(unit)
        return {"a": "auto", "f": "F"}.get(unit.strip().lower()[:1], "C")


class FakeGuard:
    def __init__(self):
        self.requests = 0

    def request(self):
        self.requests += 1


class FakeClient:
    def __init__(self):
        self.messages = []

    def write_message(self, msg):
        self.messages.append(json.loads(msg))


def handler():
    h = AmplifierWebSocket.__new__(AmplifierWebSocket)
    h.request = types.SimpleNamespace(remote_ip="192.0.2.1")
    return h


serial, guard = FakeSerial(), FakeGuard()
AmplifierWebSocket.configure(serial_handler=serial, operate_guard=guard)
handler().on_message("oper")
check("oper goes to the failsafe", guard.requests == 1 and serial.sent == [])
handler().on_message("tune")
check("other keys go to the serial handler", serial.sent == ["tune"])

AmplifierWebSocket.configure(serial_handler=serial, config_path="/etc/spe/my.yaml")
handler().on_message("oper\n")
check("no failsafe configured: oper sent as is", serial.sent == ["tune", "oper"])

handler().on_message("set_temp_unit:auto")
handler().on_message("set_temp_unit:F")
check("unit setting applied and persisted to the server's config file",
      serial.units == ["auto", "F"]
      and PERSISTED == [("auto", "/etc/spe/my.yaml"), ("F", "/etc/spe/my.yaml")],
      f"{serial.units} {PERSISTED}")

client = FakeClient()
AmplifierWebSocket.clients = {client}
AmplifierWebSocket.broadcast_notice("OPERATE refused: the amp stayed in STANDBY",
                                    "warning")
msg = client.messages[-1]
check("notice shape", msg.get("amp_notice", "").startswith("OPERATE refused")
      and msg.get("level") == "warning" and "ts" in msg
      and "op_status" not in msg, str(msg))
AmplifierWebSocket.clients = set()

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
