#!/usr/bin/env python3
"""sweep.limits_khz parsing (spe/config.py _load_sweep).

No pyyaml needed: the loader is fed the already-parsed ``sweep:`` dict,
the way load_config hands it over. Run: python3 tests/test_sweep_config.py
"""
import sys
import types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# spe.config imports pyyaml at module level; _load_sweep never calls it.
if "yaml" not in sys.modules:
    try:
        import yaml  # noqa: F401
    except ImportError:
        sys.modules["yaml"] = types.ModuleType("yaml")

from spe.config import SweepConfig, _load_sweep  # noqa: E402

FAILURES = []


def check(label, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


def load(raw):
    s = SweepConfig()
    _load_sweep(s, raw)
    return s.limits_khz


got = load({"limits_khz": {"80m": [3500, 3700], "40m": [7000, 7200]}})
check("lists", got == {"80m": (3500, 3700), "40m": (7000, 7200)}, str(got))

got = load({"limits_khz": {"80M": "3500-3700", 40: "7000 - 7200"}})
check("strings, case, bare band number",
      got == {"80m": (3500, 3700), "40m": (7000, 7200)}, str(got))

got = load({"limits_khz": {"80m": [3700, 3500], "40m": [7000],
                           "20m": "abc", "11m": [27000, 27500],
                           "30m": [True, 10150], "17m": [18068, 18100]}})
check("bad entries dropped, good one kept", got == {"17m": (18068, 18100)},
      str(got))

check("no limits_khz key", load({}) == {})
check("limits_khz not a map", load({"limits_khz": [3500, 3700]}) == {})
check("default is empty", SweepConfig().limits_khz == {})

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): {FAILURES}")
    sys.exit(1)
print("ALL PASS")
