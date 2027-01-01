import re
import yaml
import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class SerialConfig:
    port: str = "/dev/ttyUSB0"
    baudrate: int = 115200
    timeout: float = 1.0
    # Optional path to a debug raw-byte log. When set, every chunk of
    # bytes the amp sends gets appended verbatim with a monotonic
    # timestamp so we can see frame types the parser drops (anything
    # that's not CSV CNT=0x43 or RCU type=0x6A). Off by default —
    # production should not run with this on; it grows unbounded.
    # Investigation-only.
    debug_raw_log: str = ""


@dataclass
class ServerConfig:
    port: int = 8888
    host: str = "0.0.0.0"


@dataclass
class PollingConfig:
    tx_interval: float = 0.2
    idle_interval: float = 1.0
    heartbeat: float = 15.0              # force state re-broadcast every N s
    presence_heartbeat: float = 5.0      # presence/serial-status heartbeat msg every N s
    amp_alive_threshold: float = 3.0     # frames within N s ⇒ amp considered "up"
    # Reopen the serial port after N s with no bytes at all (USB read-stall
    # recovery; keeps DTR/RTS; backs off to 60 s while silent). 0 = off.
    # 2 s: a healthy amp is never silent that long (the poll runs every
    # idle_interval and the RCU tick every 0.5 s), and a stall costs 2-3 s.
    stall_reopen: float = 2.0


@dataclass
class FlexConfig:
    """Connection to the rig that drives the SPE.

    Phase 1 of the band-sweep work (see spe/flex.py) — the client lives
    on the Pi alongside the existing serial machinery, no integration
    with the main poll/broadcast loops yet. Set ``enabled: true`` and
    fill in ``host`` to let the upcoming tune-flow orchestrator find
    the radio. Leaving ``enabled: false`` (the default) keeps spe-remote
    behaving exactly as before.
    """
    enabled: bool = False
    host: str = ""              # Static LAN IP of the Flex; leave empty to auto-discover via SmartSDR UDP multicast (port 4992)
    port: int = 4992            # SmartSDR TCP control port
    slice_rx: int = 0           # Which slice to drive during tune cycles
    tune_power_watts: int = 10  # Carrier power for ATU tunes; SPE wants 2-15W


@dataclass
class TciConfig:
    """Connection to an ExpertSDR3 / SunSDR radio over TCI.

    TCI is the WebSocket text protocol Expert Electronics radios speak
    (default port 50001). An alternative tune backend to Flex — see
    spe/tci.py. ``trx`` selects which receiver to key.
    """
    host: str = "127.0.0.1"     # ExpertSDR3 / SunSDR TCI host
    port: int = 50001           # TCI WebSocket port
    trx: int = 0                # which TRX/receiver to drive (0 or 1)
    mode: str = "CW"            # mode set on the tuned TRX
    tune_drive: int = 0         # tune-power percent; 0 ⇒ leave to ExpertSDR


@dataclass
class RadioConfig:
    """Which tune backend is active.

    ``kind`` selects the radio family the tune orchestrator drives:
    ``"flex"`` (SmartSDR), ``"tci"`` (ExpertSDR3 / SunSDR), or ``"none"``
    (no rig — tune commands fail cleanly). Clients can change this at
    runtime over the WebSocket; it persists back to config.yaml.
    """
    kind: str = "none"          # flex | tci | none


@dataclass
class AmpConfig:
    """Amp-side characteristics that the protocol doesn't report.

    The STATUS frame gives temperatures as unit-less numbers — the user
    picks Celsius or Fahrenheit in the front-panel setup menu. The amp's
    home screen shows the unit (``29°C``), so "auto" follows it. "C" or
    "F" fixes the unit, for a screen layout the server can't read.
    """
    temperature_unit: str = "auto"  # "auto", "C" or "F"


@dataclass
class UpdatesConfig:
    """GitHub release update check (spe/update_check.py).

    When ``check`` is on (the default) the server asks the GitHub API for
    the latest spe-remote release shortly after start and then once a day,
    and the dashboard shows a banner when a newer one is out. It never
    updates anything by itself.
    """
    check: bool = True


@dataclass
class TcpPassthroughConfig:
    """Raw-TCP pass-through of the amp's serial protocol
    (spe/tcp_passthrough.py), for apps written for a directly attached amp.

    Off unless a ``tcp:`` section turns it on. Not in the committed
    config.yaml, for the reason ``updates:`` isn't: a deployed config.yaml
    is tracked and rewritten in place, so a commit touching it can make that
    install's ``git pull`` refuse. No authentication: whoever reaches the
    port can send every amp command; SWITCH OFF only with
    ``allow_power_off`` (default off, since power ON is not reachable
    over TCP).
    """
    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = 4002           # 4001 is the LP-100A server's
    max_clients: int = 4
    allow_power_off: bool = False


@dataclass
class SweepConfig:
    """Band plan for the band sweep (spe/tune_orchestrator.py).

    ``region`` picks a built-in band plan, a set of tuning ranges
    (``SWEEP_REGIONS`` in spe/spe_band_table.py: r1, r2, r3, vu; "" = none).
    These make tuning quicker; they are not a statement of allocations. ``limits_khz`` maps a
    band name to ``(low_khz, high_khz)`` and overrides the region for that
    band. A sweep of a limited band only visits the manual's sub-band
    centres inside the range; other bands sweep every in-band centre.

    Off unless a ``sweep:`` section sets it (./configure.sh asks for the
    region). Not in the committed config.yaml, for the reason ``tcp:``
    isn't (see TcpPassthroughConfig).
    """
    region: str = ""
    limits_khz: dict = field(default_factory=dict)
    # Refuse to key a tune while the amp reports a different band from the
    # radio. Turn off only for an amp with no CAT link to the radio, which
    # changes band once it sees the carrier.
    band_check: bool = True

    def effective_limits(self) -> dict:
        """The region's limits with ``limits_khz`` laid over them."""
        from spe.spe_band_table import SWEEP_REGIONS
        limits = dict(SWEEP_REGIONS[self.region][1]) if self.region in SWEEP_REGIONS else {}
        limits.update(self.limits_khz)
        return limits

    def describe(self) -> str:
        """One line for the start log, e.g. ``India (VU): 160m 1800-2000,
        80m 3500-3700, 40m 7000-7200 kHz``. Empty when nothing is limited."""
        from spe.spe_band_table import SWEEP_REGIONS
        limits = self.effective_limits()
        if not limits:
            return ""
        name = SWEEP_REGIONS[self.region][0] if self.region in SWEEP_REGIONS else "custom"
        if self.region and self.limits_khz:
            name += " + limits_khz for " + ", ".join(self.limits_khz)
        bands = ", ".join(f"{b} {lo}-{hi}" for b, (lo, hi) in limits.items())
        return f"{name}: {bands} kHz"


@dataclass
class AppConfig:
    serial: SerialConfig = field(default_factory=SerialConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    polling: PollingConfig = field(default_factory=PollingConfig)
    amp: AmpConfig = field(default_factory=AmpConfig)
    flex: FlexConfig = field(default_factory=FlexConfig)
    tci: TciConfig = field(default_factory=TciConfig)
    radio: RadioConfig = field(default_factory=RadioConfig)
    updates: UpdatesConfig = field(default_factory=UpdatesConfig)
    tcp: TcpPassthroughConfig = field(default_factory=TcpPassthroughConfig)
    sweep: SweepConfig = field(default_factory=SweepConfig)
    log_level: str = "INFO"


def normalise_temperature_unit(unit) -> str:
    """"auto", "C" or "F" from whatever config.yaml or a client gave."""
    u = str(unit).strip().upper()
    if u.startswith("A"):
        return "auto"
    return "F" if u.startswith("F") else "C"


def persist_temperature_unit(unit: str, path: str = "config.yaml") -> bool:
    """Rewrite ``amp.temperature_unit`` in ``config.yaml`` in place.

    Uses a line-based regex substitution so comments and unrelated keys
    survive untouched (PyYAML's dump would drop all of those). If the
    ``amp:`` section doesn't exist yet, append a minimal one. Returns
    True on success.
    """
    unit = normalise_temperature_unit(unit)
    p = Path(path)
    if not p.exists():
        logger.warning(f"Cannot persist unit: {path} does not exist")
        return False

    text = p.read_text()
    pattern = re.compile(
        r"^(\s*temperature_unit\s*:\s*)([A-Za-z]+)(\s*(?:#.*)?)$",
        re.MULTILINE,
    )
    if pattern.search(text):
        new_text = pattern.sub(lambda m: f"{m.group(1)}{unit}{m.group(3)}", text)
    else:
        # Section not present — append it. Preserves the rest of the file.
        suffix = "\n\namp:\n  temperature_unit: " + unit + "\n"
        new_text = text.rstrip() + suffix

    if new_text == text:
        return True  # Already at the requested value.

    try:
        p.write_text(new_text)
        logger.info(f"Persisted temperature_unit={unit} to {path}")
        return True
    except OSError as e:
        logger.warning(f"Failed to persist temperature_unit: {e}")
        return False


def _fmt_value(value) -> str:
    """Format a Python value as the YAML scalar to write. Booleans →
    true/false, ints bare, strings quoted only when they look like a host
    (contain a dot/colon) or are empty — matching config.yaml's style
    (hosts quoted, barewords like ``flex``/``CW`` unquoted)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    s = str(value)
    if s == "" or "." in s or ":" in s:
        return '"%s"' % s
    return s


_SECTION_HDR = re.compile(r"^([A-Za-z0-9_]+):\s*(#.*)?$")
_KEY_LINE = re.compile(r"^(\s+)([A-Za-z0-9_]+)(\s*:\s*)(.*?)(\s+#.*)?\s*$")


def _insert_at(lines: list, hdr_idx: int) -> int:
    """Index to insert a new key at, for the section whose header is at
    ``hdr_idx``: just after the section's *last* existing key.

    Not straight after the header — a section's explanatory comments sit
    between the header and its keys, and inserting above them pushed new
    keys away from the comments that describe the block (config.yaml is
    meant to stay readable by hand). Falls back to the line after the
    header for a section that has no keys yet.
    """
    last_key = hdr_idx
    for i in range(hdr_idx + 1, len(lines)):
        if _SECTION_HDR.match(lines[i]):
            break                      # next section starts here
        if _KEY_LINE.match(lines[i]):
            last_key = i
    return last_key + 1


def persist_values(changes: dict, path: str = "config.yaml") -> bool:
    """Write ``changes`` into ``config.yaml`` in place, preserving comments.

    ``changes`` maps dotted ``"section.key"`` to a value. Uses section-aware
    line substitution (the same comment-preserving approach as
    :func:`persist_temperature_unit`) so the rest of the file — including
    all explanatory comments — survives. Keys not present are inserted under
    their section (creating the section if needed). Returns True on success.
    """
    p = Path(path)
    if not p.exists():
        logger.warning(f"Cannot persist config: {path} does not exist")
        return False

    by_section: dict = {}
    for dotted, val in changes.items():
        section, key = dotted.split(".", 1)
        by_section.setdefault(section, {})[key] = val
    remaining = {(s, k) for s, kv in by_section.items() for k in kv}

    text = p.read_text()
    out, cur = [], None
    for line in text.split("\n"):
        m = _SECTION_HDR.match(line)
        if m:
            cur = m.group(1)
            out.append(line)
            continue
        if cur in by_section:
            km = _KEY_LINE.match(line)
            if km and km.group(2) in by_section[cur]:
                indent, k, sep, _old, comment = km.groups()
                out.append(f"{indent}{k}{sep}{_fmt_value(by_section[cur][k])}{comment or ''}")
                remaining.discard((cur, k))
                continue
        out.append(line)

    # Insert any keys/sections that didn't already exist.
    for section in by_section:
        missing = {k: by_section[section][k] for s, k in remaining if s == section}
        if not missing:
            continue
        block = [f"  {k}: {_fmt_value(v)}" for k, v in missing.items()]
        hdr_idx = next(
            (i for i, l in enumerate(out)
             if re.match(rf"^{re.escape(section)}:\s*(#.*)?$", l)),
            None,
        )
        if hdr_idx is not None:
            at = _insert_at(out, hdr_idx)
            out[at:at] = block
        else:
            if out and out[-1].strip() != "":
                out.append("")
            out.append(f"{section}:")
            out.extend(block)

    new_text = "\n".join(out)
    if new_text == text:
        return True
    try:
        p.write_text(new_text)
        logger.info(f"Persisted {len(changes)} config value(s) to {path}")
        return True
    except OSError as e:
        logger.warning(f"Failed to persist config: {e}")
        return False


def _as_bool(value, default: bool) -> bool:
    """YAML booleans pass through; quoted "false"/"off"/"no"/"0" and
    friends are honoured too; anything unrecognised keeps ``default``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("false", "no", "off", "0"):
        return False
    if s in ("true", "yes", "on", "1"):
        return True
    return default


def _load_tcp(tcp: TcpPassthroughConfig, raw: dict) -> None:
    """Fill ``tcp`` from the ``tcp:`` section. A bad port or max_clients
    keeps the default with a warning rather than stopping the server."""
    tcp.enabled = _as_bool(raw.get("enabled", False), default=False)
    tcp.allow_power_off = _as_bool(raw.get("allow_power_off", False),
                                   default=False)
    if raw.get("host") is not None:
        tcp.host = str(raw["host"]).strip()
    for key, lo, hi in (("port", 1, 65535), ("max_clients", 1, 64)):
        if key not in raw:
            continue
        try:
            value = int(raw[key])
        except (TypeError, ValueError):
            value = None
        if value is None or isinstance(raw[key], bool) or not lo <= value <= hi:
            logger.warning(
                f"tcp.{key}: {raw[key]!r} is not a number in {lo}-{hi}; "
                f"using {getattr(tcp, key)}"
            )
            continue
        setattr(tcp, key, value)


def _parse_limit(value):
    """``[3500, 3700]`` or ``"3500-3700"`` -> ``(3500, 3700)``, else None."""
    if isinstance(value, str):
        parts = value.replace(" ", "").split("-")
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        return None
    if len(parts) != 2:
        return None
    try:
        low, high = (int(float(x)) for x in parts)
    except (TypeError, ValueError):
        return None
    if any(isinstance(x, bool) for x in parts) or low >= high:
        return None
    return (low, high)


def _load_sweep(sweep: SweepConfig, raw: dict) -> None:
    """Fill ``sweep`` from the ``sweep:`` section. An unknown region, an
    unknown band or a bad range is skipped with a warning; the band then
    sweeps in full rather than stopping the server."""
    from spe.spe_band_table import BAND_TABLE, region_key
    if "region" in raw:
        try:
            sweep.region = region_key(raw["region"])
        except ValueError as e:
            logger.warning(f"sweep.region: {e}; no band plan applied")
    if "band_check" in raw:
        if isinstance(raw["band_check"], bool):
            sweep.band_check = raw["band_check"]
        else:
            logger.warning(f"sweep.band_check: {raw['band_check']!r} is not "
                           "true or false; the check stays on")
    limits = raw.get("limits_khz")
    if limits is None:
        return
    if not isinstance(limits, dict):
        logger.warning(f"sweep.limits_khz: {limits!r} is not a band map; ignored")
        return
    for band, value in limits.items():
        key = str(band).strip().lower()
        if key not in BAND_TABLE and key + "m" in BAND_TABLE:
            key += "m"
        if key not in BAND_TABLE:
            logger.warning(f"sweep.limits_khz: unknown band {band!r}; ignored")
            continue
        rng = _parse_limit(value)
        if rng is None:
            logger.warning(
                f"sweep.limits_khz.{band}: {value!r} is not [low, high] kHz "
                f"with low < high; {key} sweeps in full"
            )
            continue
        sweep.limits_khz[key] = rng


def load_config(path: str = "config.yaml") -> AppConfig:
    config = AppConfig()
    config_path = Path(path)

    if config_path.exists():
        with open(config_path) as f:
            raw = yaml.safe_load(f) or {}

        if "serial" in raw:
            for k, v in raw["serial"].items():
                if hasattr(config.serial, k):
                    setattr(config.serial, k, v)

        if "server" in raw:
            for k, v in raw["server"].items():
                if hasattr(config.server, k):
                    setattr(config.server, k, v)

        if "polling" in raw:
            for k, v in raw["polling"].items():
                if hasattr(config.polling, k):
                    setattr(config.polling, k, v)

        if "amp" in raw:
            for k, v in raw["amp"].items():
                if hasattr(config.amp, k):
                    setattr(config.amp, k, v)
            # Normalise so downstream comparisons don't have to handle
            # "c" / "celsius" / "Auto" / etc.
            config.amp.temperature_unit = normalise_temperature_unit(
                config.amp.temperature_unit)

        if "flex" in raw:
            for k, v in raw["flex"].items():
                if hasattr(config.flex, k):
                    setattr(config.flex, k, v)

        if "tci" in raw:
            for k, v in raw["tci"].items():
                if hasattr(config.tci, k):
                    setattr(config.tci, k, v)

        if "radio" in raw and raw["radio"].get("kind"):
            config.radio.kind = str(raw["radio"]["kind"]).strip().lower()
        else:
            # Back-compat: configs written before the radio.kind selector
            # only had flex.enabled. Treat enabled Flex as kind=flex so
            # existing installs keep working untouched.
            config.radio.kind = "flex" if config.flex.enabled else "none"
        if config.radio.kind not in ("flex", "tci", "none"):
            logger.warning(f"Unknown radio.kind {config.radio.kind!r}; using 'none'")
            config.radio.kind = "none"

        if isinstance(raw.get("updates"), dict):
            config.updates.check = _as_bool(
                raw["updates"].get("check", True), default=True)

        if isinstance(raw.get("tcp"), dict):
            _load_tcp(config.tcp, raw["tcp"])

        if isinstance(raw.get("sweep"), dict):
            _load_sweep(config.sweep, raw["sweep"])

        if "logging" in raw:
            config.log_level = raw["logging"].get("level", "INFO")

        logger.info(f"Loaded config from {config_path}")
    else:
        logger.warning(f"Config file {config_path} not found, using defaults")

    return config
