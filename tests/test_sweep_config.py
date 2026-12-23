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


def sweep(raw):
    s = SweepConfig()
    _load_sweep(s, raw)
    return s


s = sweep({"region": "VU"})
check("region vu", s.region == "vu" and s.effective_limits() == {
    "160m": (1800, 2000), "80m": (3500, 3700), "40m": (7000, 7200),
    "6m": (50000, 54000)}, str(s.effective_limits()))
check("aliases", [sweep({"region": v}).region
                  for v in ("India", "r1", "Region 2", 3, "none", "")]
      == ["vu", "r1", "r2", "r3", "", ""])
s = sweep({"region": "r1", "limits_khz": {"80m": [3500, 3700]}})
lim = s.effective_limits()
check("limits_khz overrides the region",
      lim["80m"] == (3500, 3700) and lim["40m"] == (7000, 7200)
      and lim["160m"] == (1810, 2000), str(lim))
check("describe names both", "IARU Region 1 + limits_khz for 80m" in s.describe(),
      s.describe())
s = sweep({"region": "mars"})
check("unknown region: none, limits_khz still read",
      s.region == "" and s.effective_limits() == {})
check("band_check on by default", sweep({}).band_check is True)
check("band_check: false turns it off",
      sweep({"band_check": False}).band_check is False)
check("band_check: not a bool, stays on",
      sweep({"band_check": "maybe"}).band_check is True)
check("no region, no limits: describe empty", sweep({}).describe() == "")
check("limits only: custom", sweep({"limits_khz": {"80m": [3500, 3700]}})
      .describe() == "custom: 80m 3500-3700 kHz")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): {FAILURES}")
    sys.exit(1)
print("ALL PASS")
