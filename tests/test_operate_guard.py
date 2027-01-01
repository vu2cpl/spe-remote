#!/usr/bin/env python3
"""OPERATE failsafe for a SET menu left open (spe/operate_guard.py).

    python3 tests/test_operate_guard.py     # no hardware, no dependencies

A fake amp obeys or ignores OPERATE; the guard must press DISPLAY only
when a menu is seen on a fresh display frame, send OPERATE at most twice,
never act on a press to STANDBY, and tell the clients when OPERATE is
refused. Waits are shortened. From danweecc/SPE-dash's failsafe.
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import spe.operate_guard as og  # noqa: E402

og.WAIT_OPER = 0.3
og.DISPLAY_SETTLE = 0.05
og.POLL = 0.01

FAILURES = []


def check(label, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


class FakeAmp:
    """op_status follows OPERATE unless a menu is open (or ``stuck``);
    DISPLAY closes the menu unless ``display_closes`` is False."""

    def __init__(self, op="Stby", menu=False, stuck=False,
                 display_closes=True, alive=True, rcu_age=0.2):
        self.state = SimpleNamespace(op_status=op)
        self.last_menu_open = menu
        self.last_rcu_age = rcu_age
        self.stuck = stuck
        self.display_closes = display_closes
        self.alive = alive
        self.sent = []

    def amp_alive(self, threshold):
        return self.alive

    def send_command(self, name):
        self.sent.append(name)
        loop = asyncio.get_running_loop()
        if name == "oper" and not self.last_menu_open and not self.stuck:
            flip = "Oper" if self.state.op_status == "Stby" else "Stby"
            loop.call_later(0.05, setattr, self.state, "op_status", flip)
        if name == "display" and self.display_closes:
            loop.call_later(0.02, setattr, self, "last_menu_open", False)


async def run(amp, tune_running=False, presses=1, gap=0.0):
    notes = []
    tune = SimpleNamespace(is_running=tune_running)
    guard = og.OperateGuard(amp, lambda text, level: notes.append((level, text)),
                            tune_orchestrator=tune)
    for _ in range(presses):
        guard.request()
        await asyncio.sleep(gap)
    while guard.busy:
        await asyncio.sleep(0.01)
    return notes


async def main():
    amp = FakeAmp()
    notes = await run(amp)
    check("amp obeys: one OPERATE, no notice",
          amp.sent == ["oper"] and notes == [] and amp.state.op_status == "Oper",
          f"{amp.sent} {notes}")

    amp = FakeAmp(menu=True)
    notes = await run(amp)
    check("menu open: OPERATE, DISPLAY, OPERATE",
          amp.sent == ["oper", "display", "oper"], str(amp.sent))
    check("menu open: ends in OPERATE, one info notice, no refusal",
          amp.state.op_status == "Oper" and [n[0] for n in notes] == ["info"],
          str(notes))

    amp = FakeAmp(stuck=True)
    notes = await run(amp)
    check("no menu, amp ignores: no DISPLAY, refused",
          amp.sent == ["oper"] and notes == [("warning", og.REFUSED)],
          f"{amp.sent} {notes}")

    amp = FakeAmp(menu=True, display_closes=False)
    notes = await run(amp)
    check("DISPLAY doesn't close the menu: two OPERATEs, then refused",
          amp.sent == ["oper", "display", "oper"]
          and [n[0] for n in notes] == ["info", "warning"]
          and notes[-1][1] == og.REFUSED, f"{amp.sent} {notes}")

    amp = FakeAmp(menu=True, rcu_age=5.0)
    notes = await run(amp)
    check("menu flag from a stale frame: no DISPLAY, refused",
          amp.sent == ["oper"] and notes == [("warning", og.REFUSED)],
          f"{amp.sent} {notes}")

    amp = FakeAmp(op="Oper", menu=True)
    notes = await run(amp)
    check("press to STANDBY: sent as is, nothing checked",
          amp.sent == ["oper"] and notes == [], f"{amp.sent} {notes}")

    amp = FakeAmp(menu=True)
    notes = await run(amp, tune_running=True)
    check("during a tune: sent as is", amp.sent == ["oper"] and notes == [])

    amp = FakeAmp(alive=False, stuck=True)
    notes = await run(amp)
    check("amp not answering: sent as is, no notice",
          amp.sent == ["oper"] and notes == [])

    amp = FakeAmp(stuck=True)
    notes = await run(amp, presses=2, gap=0.05)
    check("second press while the first is checked is ignored",
          amp.sent == ["oper"], str(amp.sent))


asyncio.run(main())

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
